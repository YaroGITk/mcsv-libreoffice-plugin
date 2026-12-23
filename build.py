"""Проверка регистрации UNO и воспроизводимая сборка расширения."""

import ast
import os
import re
import shutil
import sys
import tempfile
import xml.etree.ElementTree as ET
import zipfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent
MODULES = (
    "__init__",
    "bundle",
    "cells",
    "core",
    "errors",
    "format",
    "guard",
    "legacy",
    "runtime",
    "save",
    "session",
    "storage",
    "ui",
    "validation",
)
COMPONENT = "python/mcsv_component.py"
METADATA = ("description.xml", "META-INF/manifest.xml", "Types.xcu", "Filters.xcu")
FILES = METADATA + (COMPONENT,) + tuple("python/pythonpath/mcsv/" + m + ".py" for m in MODULES)
OOR = "{http://openoffice.org/2001/registry}"
MANIFEST = "{http://openoffice.org/2001/manifest}"


def registrations(files):
    filters = ET.fromstring(files["Filters.xcu"])
    types = ET.fromstring(files["Types.xcu"])
    entries = ET.fromstring(files["META-INF/manifest.xml"])
    paths = {entry.get(MANIFEST + "full-path") for entry in entries}
    if paths != {COMPONENT, "Filters.xcu", "Types.xcu"}:
        raise ValueError("Список компонентов не совпадает с описанием OXT.")

    def properties(node):
        return {p.get(OOR + "name"): p.findtext("value") for p in node.findall("prop")}

    filter_node = filters.find("./node/node")
    type_node = types.find("./node/node")
    if filter_node is None or type_node is None:
        raise ValueError("Не найдено описание фильтра или типа файла MCSV.")
    f, t = properties(filter_node), properties(type_node)
    if not {"IMPORT", "EXPORT", "3RDPARTYFILTER"} <= set((f.get("Flags") or "").split()):
        raise ValueError("В описании фильтра UNO не хватает обязательных флагов.")
    if not (
        f.get("Type") == type_node.get(OOR + "name") == "org.csvworkspace.mcsv"
        and t.get("PreferredFilter") == filter_node.get(OOR + "name") == "MCSV Workspace"
        and t.get("Extensions") == "mcsv"
        and t.get("DetectService") == f.get("FilterService") == "org.csvworkspace.MCSVFilter"
    ):
        raise ValueError("Фильтр UNO и тип файла зарегистрированы несогласованно.")
    description = ET.fromstring(files["description.xml"])
    version = description.find("{*}version")
    if version is None or not version.get("value"):
        raise ValueError("В description.xml отсутствует версия расширения.")
    value = version.get("value")
    if not re.fullmatch(r"[0-9]+\.[0-9]+\.[0-9]+", value):
        raise ValueError("Некорректный номер версии в description.xml.")
    return value


def build(root=ROOT):
    files = {name: (root / name).read_bytes() for name in FILES}
    for name, content in files.items():
        if name.endswith(".py"):
            ast.parse(content.decode("utf-8"), filename=name)
    version = registrations(files)
    dist = root / "dist"
    dist.mkdir(exist_ok=True)
    out = dist / "csvworkspace-mcsv.oxt"
    versioned = out.with_name(f"{out.stem}-{version}.oxt")
    with tempfile.TemporaryDirectory(dir=dist) as staging:
        temp = Path(staging) / out.name
        with zipfile.ZipFile(temp, "w") as archive:
            for name, content in files.items():
                entry = zipfile.ZipInfo(name)
                entry.create_system = 3
                entry.external_attr = 0o100644 << 16
                archive.writestr(entry, content, compress_type=zipfile.ZIP_DEFLATED)
        with zipfile.ZipFile(temp) as archive:
            if archive.testzip() or archive.namelist() != list(FILES):
                raise ValueError("Собранный файл OXT не прошёл проверку.")
        copy = temp.with_name(versioned.name)
        shutil.copyfile(temp, copy)
        os.replace(copy, versioned)
        os.replace(temp, out)
    return version, out


def main() -> None:
    try:
        version, path = build()
    except OSError as exc:
        raise SystemExit(
            f"Ошибка сборки. Проверьте доступ к файлу {exc.filename or ROOT}."
        ) from None
    except ET.ParseError as exc:
        raise SystemExit(f"Ошибка XML в строке {exc.position[0]}.") from None
    except SyntaxError as exc:
        raise SystemExit(
            f"Ошибка синтаксиса в файле {exc.filename}, строка {exc.lineno}."
        ) from None
    except UnicodeError:
        raise SystemExit("Ошибка сборки. Проверьте кодировку UTF-8 исходных файлов.") from None
    except ValueError as exc:
        raise SystemExit(f"Ошибка сборки. {exc}") from None
    print(f"Собрано расширение MCSV Workspace {version}")
    print(path)


if __name__ == "__main__":
    # В перенаправленном выводе Windows может выбрать кодировку без кириллицы.
    if not sys.stdout.isatty():
        sys.stdout.reconfigure(encoding="utf-8")
    main()
