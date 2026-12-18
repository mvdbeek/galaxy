"""The attribute files of a model store directory.

A model store directory holds one JSON file of attributes per kind of exported object,
next to the dataset files. Reading and writing these files does not need the model, so
code that runs without a Galaxy app, like the metadata process, can use this module
without importing ``galaxy.model``.
"""

import json
import os
from typing import Any

from galaxy.util.json import SafeJsonEncoder

ATTRS_FILENAME_HISTORY = "history_attrs.txt"
ATTRS_FILENAME_DATASETS = "datasets_attrs.txt"
# Datasets exported without their files, e.g. the inputs of exported jobs.
ATTRS_FILENAME_DATASETS_PROVENANCE = f"{ATTRS_FILENAME_DATASETS}.provenance"
ATTRS_FILENAME_JOBS = "jobs_attrs.txt"
ATTRS_FILENAME_IMPLICIT_COLLECTION_JOBS = "implicit_collection_jobs_attrs.txt"
ATTRS_FILENAME_COLLECTIONS = "collections_attrs.txt"
ATTRS_FILENAME_EXPORT = "export_attrs.txt"
ATTRS_FILENAME_LIBRARIES = "libraries_attrs.txt"
ATTRS_FILENAME_LIBRARY_FOLDERS = "library_folders_attrs.txt"
ATTRS_FILENAME_INVOCATIONS = "invocation_attrs.txt"
ATTRS_FILENAME_CONVERSIONS = "implicit_dataset_conversions.txt"
TRACEBACK = "traceback.txt"

# The version of the directory layout, written to ATTRS_FILENAME_EXPORT. Directories
# without that file are in the layout of Galaxy 19.01.
GALAXY_EXPORT_VERSION = "2"

json_encoder = SafeJsonEncoder(sort_keys=True)


class ModelStoreDirectory:
    """Read and write the attribute files of the model store directory at ``path``."""

    def __init__(self, path: str | os.PathLike[str]) -> None:
        self.path = path

    def file_path(self, filename: str) -> str:
        return os.path.join(self.path, filename)

    def has(self, filename: str) -> bool:
        return os.path.exists(self.file_path(filename))

    def read(self, filename: str) -> Any:
        """Return the attributes in ``filename``, raising ``FileNotFoundError`` if there is none."""
        with open(self.file_path(filename)) as f:
            return json.load(f)

    def read_list(self, filename: str) -> list[dict[str, Any]]:
        """Return the list of object attributes in ``filename``, or an empty list if there is none."""
        try:
            attrs: list[dict[str, Any]] = self.read(filename)
        except FileNotFoundError:
            return []
        return attrs

    def write(self, filename: str, attrs: Any) -> None:
        with open(self.file_path(filename), "w") as f:
            f.write(json_encoder.encode(attrs))

    def is_versioned(self) -> bool:
        """Whether the directory has the layout of :data:`GALAXY_EXPORT_VERSION`, not that of Galaxy 19.01."""
        return self.has(ATTRS_FILENAME_EXPORT)

    def write_export_attrs(self) -> None:
        self.write(ATTRS_FILENAME_EXPORT, {"galaxy_export_version": GALAXY_EXPORT_VERSION})
