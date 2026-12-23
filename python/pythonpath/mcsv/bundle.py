"""Перенос первого экспорта в отдельную папку набора."""

from pathlib import Path

from .errors import ConflictError
from .format import default_delimiter
from .guard import check_data_aliases, check_unchanged, lock_for, verify_file
from .save import remove_obsolete
from .storage import check_legacy_state, data_root, read_manifest, same_path


def bundle_path(path) -> Path:
    path = Path(path).absolute()
    if path.parent.name == path.stem or (path.parent / ".mcsv" / ".bundle").is_file():
        return path
    return path.parent / path.stem / path.name


def remove_empty_service_dirs(parent):
    hidden = Path(parent) / ".mcsv"
    if hidden.is_symlink():
        return
    for path in (hidden / ".locks", hidden):
        if path.is_symlink():
            continue
        try:
            path.rmdir()
        except OSError:
            pass


def complete_relocation(source, config, baseline, target, target_baseline):
    """Удаляет первый экспорт после проверки обеих копий."""
    source_root = data_root(source, config)
    with lock_for(source_root):
        target_config = read_manifest(target)
        if not target_config or config["version"] != 2 or target_config["version"] != 2:
            raise ConflictError("Не подтверждён формат перенесённого набора.")
        target_root = data_root(target, target_config)
        if same_path(source_root, target_root):
            raise ConflictError("Каталоги исходного набора и копии совпадают.")
        with lock_for(target_root):
            check_data_aliases(source, source_root)
            check_unchanged(target, target_baseline, target_config)
            check_unchanged(source, baseline, config)
            if (
                config["sheets"] != target_config["sheets"]
                or default_delimiter(config) != default_delimiter(target_config)
                or any(target_baseline.get(k) != v for k, v in baseline.items() if k != "manifest")
            ):
                raise ConflictError("Данные копии отличаются. Исходный набор сохранён.")
            check_legacy_state(source_root)
            remove_obsolete(source_root, config, set(), baseline)
            if not (source_root / ".DS_Store").is_file():
                source_root.rmdir()
            verify_file(Path(source), baseline["manifest"])
            Path(source).unlink()
    remove_empty_service_dirs(Path(source).parent)
