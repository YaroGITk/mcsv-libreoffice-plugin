"""Проверка установленного OXT внутри Calc без внешнего Python UNO."""

import argparse
import errno
import os
import shutil
import subprocess
import sys
import tempfile
import traceback
import unittest
from pathlib import Path
from unittest.mock import patch


def install(ctx, tests):
    import uno
    import unohelper
    from com.sun.star.deployment import InstallException
    from com.sun.star.task import XInteractionHandler
    from com.sun.star.ucb import XCommandEnvironment

    class Handler(unohelper.Base, XInteractionHandler):
        def handle(self, request):
            problem = request.getRequest()
            if isinstance(problem, InstallException) and "MCSV Workspace" in problem.Message:
                approve = uno.getTypeByName("com.sun.star.task.XInteractionApprove")
                for choice in request.getContinuations():
                    if choice.queryInterface(approve):
                        choice.select()
                        return

    class Environment(unohelper.Base, XCommandEnvironment):
        def getInteractionHandler(self):
            return Handler()

        def getProgressHandler(self):
            return None

    manager = ctx.getValueByName("/singletons/com.sun.star.deployment.ExtensionManager")
    package = tests.parent / "dist/csvworkspace-mcsv.oxt"
    if not manager.addExtension(package.as_uri(), (), "user", None, Environment()):
        raise RuntimeError("Calc не установил расширение.")


def verify(ctx, tests, folder, report):
    sys.path.insert(0, str(tests))
    from test_calc_session import SessionCases

    if not ctx.ServiceManager.createInstanceWithContext("org.csvworkspace.MCSVFilter", ctx):
        raise RuntimeError("Фильтр не зарегистрирован.")
    from com.sun.star.io import IOException

    from mcsv import core, save, session

    toolkit = ctx.ServiceManager.createInstanceWithContext("com.sun.star.awt.Toolkit", ctx)

    class InstalledTests(SessionCases, unittest.TestCase):
        def setUp(self):
            self.folder = Path(tempfile.mkdtemp(dir=folder))
            self.desktop = globals()["XSCRIPTCONTEXT"].getDesktop()
            self.configure()

        def wait_for_events(self):
            toolkit.processEventsToIdle()

        def test_russian_default_number_format(self):
            doc = self.new_book("001.25")
            try:
                cell = doc.Sheets.getByIndex(0).getCellByPosition(1, 0)
                cell.Value = 0.1
                self.assertEqual(cell.String, "0,1")
                path = self.folder / "locale.mcsv"
                doc.storeToURL(path.as_uri(), self.options)
                self.assert_export(path, {"Shared": [["001.25", "0,1"]]})
            finally:
                doc.close(True)

        def disk_full(self, failed):
            stage = save.staged_write

            def write(path, *args, **kwargs):
                if path.name == failed + ".csv":
                    raise OSError(errno.ENOSPC, "disk full")
                return stage(path, *args, **kwargs)

            return patch.object(save, "staged_write", write)

        def test_disk_full_and_retry(self):
            for change in ("edit", "add", "rename"):
                second = "Renamed" if change == "rename" else "Second"
                for failed in ("First", second):
                    with self.subTest(change=change, failed=failed):
                        files = {"First": b"one\n"}
                        if change != "add":
                            files["Second"] = b"two\n"
                        path, root = self.make_workspace(change + failed, files)
                        before = core.fingerprint(path)
                        doc = self.open_workspace(path)
                        try:
                            sheets = doc.Sheets
                            sheets.getByIndex(0).getCellByPosition(0, 0).String = "changed"
                            if change == "add":
                                sheets.insertNewByName(second, 1)
                            elif change == "rename":
                                sheets.getByIndex(1).Name = second
                            sheets.getByIndex(1).getCellByPosition(0, 0).String = "edited"
                            with self.disk_full(failed), self.assertRaises(IOException):
                                doc.store()
                            self.assertTrue(doc.isModified())
                            self.assertEqual(core.fingerprint(path), before)
                            self.assertEqual(set(root.parent.iterdir()), {root})
                            doc.store()
                            self.assert_export(path, {"First": [["changed"]], second: [["edited"]]})
                        finally:
                            doc.close(True)

        def test_locked_new_csv_after_output_stream_flush(self):
            path, root = self.make_workspace("locked", {"A": b"one\n", "B": b"two\n"})
            before = core.fingerprint(path)
            doc = self.open_workspace(path)
            replace = os.replace

            def locked(source, target):
                if target == root / "Renamed.csv":
                    raise PermissionError("locked")
                return replace(source, target)

            try:
                doc.Sheets.getByIndex(0).getCellByPosition(0, 0).String = "edited"
                doc.Sheets.getByIndex(1).Name = "Renamed"
                with patch.object(os, "replace", locked), self.assertRaises(IOException):
                    doc.store()
                self.assertTrue(doc.isModified())
                self.assertEqual(core.fingerprint(path), before)
                copy = self.folder / "copy.mcsv"
                doc.storeToURL(copy.as_uri(), self.options)
                self.assert_export(copy, {"A": [["edited"]], "Renamed": [["two"]]})
                self.assertEqual(core.fingerprint(path), before)
                doc.store()
                self.assert_export(path, {"A": [["edited"]], "Renamed": [["two"]]})
            finally:
                doc.close(True)

        def test_failed_background_export(self):
            doc = self.new_book("one")
            doc.Sheets.insertNewByName("Second", 1)
            doc.Sheets.getByIndex(1).getCellByPosition(0, 0).String = "two"
            try:
                for failed in ("Shared", "Second"):
                    with self.subTest(failed=failed):
                        path = self.folder / (failed + ".mcsv")
                        with self.disk_full(failed), self.assertRaises(IOException):
                            doc.storeToURL(path.as_uri(), self.options)
                        self.assertFalse(path.exists())
                        self.assertFalse(core.data_root(path).exists())
                        doc.storeToURL(path.as_uri(), self.options)
                        self.assert_export(path, {"Shared": [["one"]], "Second": [["two"]]})
            finally:
                doc.close(True)

        def tearDown(self):
            self.wait_for_events()
            self.assertFalse(session.SESSIONS, "Остались открытые сеансы MCSV.")

    suite = unittest.defaultTestLoader.loadTestsFromTestCase(InstalledTests)
    if not unittest.TextTestRunner(stream=report, verbosity=2).run(suite).wasSuccessful():
        raise AssertionError("Ошибка проверки установленного расширения.")


def run_in_calc(*args):
    """Точка входа макроса в одноразовом профиле."""
    ctx = globals()["XSCRIPTCONTEXT"].getComponentContext()
    tests = Path(os.environ["MCSV_TESTS"])
    result = Path(os.environ["MCSV_RESULT"])
    with result.open("w", encoding="utf-8") as report:
        try:
            if result.stem == "install":
                install(ctx, tests)
            else:
                verify(ctx, tests, result.parent, report)
        except Exception:
            traceback.print_exc(file=report)
        else:
            print("OK", file=report)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("soffice", type=Path)
    office = parser.parse_args().soffice.resolve()
    tests = Path(__file__).resolve().parent
    with tempfile.TemporaryDirectory() as work:
        folder = Path(work).resolve()
        profile = folder / "profile"
        scripts = profile / "user/Scripts/python"
        scripts.mkdir(parents=True)
        (profile / "user/registrymodifications.xcu").write_text(
            '<oor:items xmlns:oor="http://openoffice.org/2001/registry">'
            '<item oor:path="/org.openoffice.Setup/L10N">'
            '<prop oor:name="ooSetupSystemLocale" oor:op="fuse"><value>ru-RU</value></prop>'
            "</item></oor:items>",
            encoding="utf-8",
        )
        shutil.copyfile(__file__, scripts / "mcsv_tests.py")
        option = "-env:UserInstallation=" + profile.as_uri()
        macro = "vnd.sun.star.script:mcsv_tests.py$run_in_calc?language=Python&location=user"
        for phase in ("install", "verify"):
            if phase == "install" and sys.platform.startswith("linux"):
                # В системном PyUNO Ubuntu чтение диалога установки вызывает SystemError.
                package = tests.parent / "dist/csvworkspace-mcsv.oxt"
                subprocess.run(
                    [office.with_name("unopkg"), "add", option, package], check=True, timeout=90
                )
                continue
            result = folder / (phase + ".txt")
            subprocess.run(
                [office, option, "--headless", "--norestore", macro],
                env=dict(os.environ, MCSV_TESTS=str(tests), MCSV_RESULT=str(result)),
                check=True,
                timeout=120,
            )
            if not result.is_file():
                raise SystemExit(
                    "Calc не запустил макрос. Проверьте поддержку Python в LibreOffice."
                )
            output = result.read_text(encoding="utf-8")
            print(output, end="")
            if not output.endswith("OK\n"):
                raise SystemExit(1)

        from test_calc import CalcTests

        CalcTests().check_round_trip(folder, office, option)
        print("Проверена конвертация ODS → MCSV → XLSX.")


if __name__ == "__main__":
    main()
