"""Публичные функции MCSV для программной работы с наборами без LibreOffice."""

import uuid

from .bundle import bundle_path, complete_relocation
from .errors import ConflictError, FormatError
from .format import (
    VERSION,
    decode,
    default_delimiter,
    delimiter_value,
    encode,
    filename,
    filename_key,
    new_config,
    new_sheet,
    normalize,
    validate,
    validate_directory,
)
from .guard import SaveLock, check_data_aliases, check_unchanged, lock_for
from .save import PreparedSave, prepare_save, save_workspace
from .storage import (
    atomic_write,
    csv_path,
    data_root,
    file_digest,
    fingerprint,
    iter_sheet,
    peek_manifest,
    read_manifest,
    read_state,
    read_workspace,
    same_path,
)
from .validation import MAX_FIELD_CHARS, MAX_MANIFEST_BYTES, validate_delimiter, validate_name

__all__ = [
    "MAX_FIELD_CHARS",
    "MAX_MANIFEST_BYTES",
    "VERSION",
    "ConflictError",
    "FormatError",
    "PreparedSave",
    "SaveLock",
    "atomic_write",
    "bundle_path",
    "check_data_aliases",
    "check_unchanged",
    "complete_relocation",
    "csv_path",
    "data_root",
    "decode",
    "default_delimiter",
    "delimiter_value",
    "encode",
    "file_digest",
    "filename",
    "filename_key",
    "fingerprint",
    "iter_sheet",
    "lock_for",
    "new_config",
    "new_id",
    "new_sheet",
    "normalize",
    "peek_manifest",
    "prepare_save",
    "read_manifest",
    "read_state",
    "read_workspace",
    "same_path",
    "save_workspace",
    "validate",
    "validate_delimiter",
    "validate_directory",
    "validate_name",
]


def new_id() -> str:
    return uuid.uuid4().hex
