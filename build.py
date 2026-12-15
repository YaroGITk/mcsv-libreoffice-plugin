"""Validate the UNO registrations and build a reproducible, self-contained OXT."""
import ast
import os
import tempfile
import xml.etree.ElementTree as ET
import zipfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent
MODULES = ("__init__", "cells", "core", "guard", "legacy", "runtime", "ui")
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
        raise ValueError("OXT manifest does not match the component list")

    def properties(node):
        return {p.get(OOR + "name"): p.findtext("value") for p in node.findall("prop")}

    filter_node = filters.find("./node/node")
    type_node = types.find("./node/node")
    f, t = properties(filter_node), properties(type_node)
    if not {"IMPORT", "EXPORT", "3RDPARTYFILTER"} <= set((f.get("Flags") or "").split()):
        raise ValueError("Missing UNO filter flags")
    if not (f["Type"] == type_node.get(OOR + "name") == "org.csvworkspace.mcsv"
            and t["PreferredFilter"] == filter_node.get(OOR + "name") == "MCSV Workspace"
            and t["Extensions"] == "mcsv"
            and t["DetectService"] == f["FilterService"] == "org.csvworkspace.MCSVFilter"):
        raise ValueError("Inconsistent UNO filter/type registration")
    description = ET.fromstring(files["description.xml"])
    return description.find("{*}version").attrib["value"]


def build(root=ROOT):
    files = {name: (root / name).read_bytes() for name in FILES}
    for name, content in files.items():
        if name.endswith(".py"):
            ast.parse(content.decode("utf-8"), filename=name)
    version = registrations(files)
    dist = root / "dist"
    dist.mkdir(exist_ok=True)
    out = dist / "csvworkspace-mcsv.oxt"
    fd, temp = tempfile.mkstemp(dir=dist, suffix=".tmp")
    try:
        with os.fdopen(fd, "wb") as stream, zipfile.ZipFile(stream, "w") as archive:
            for name, content in files.items():
                entry = zipfile.ZipInfo(name)
                entry.create_system = 3
                entry.external_attr = 0o100644 << 16
                archive.writestr(entry, content, compress_type=zipfile.ZIP_DEFLATED)
        with zipfile.ZipFile(temp) as archive:
            if archive.testzip() or archive.namelist() != list(FILES):
                raise ValueError("Invalid OXT")
        os.replace(temp, out)
    finally:
        if os.path.exists(temp):
            os.unlink(temp)
    return version, out


if __name__ == "__main__":
    version, path = build()
    print("MCSV Workspace", version)
    print(path)
