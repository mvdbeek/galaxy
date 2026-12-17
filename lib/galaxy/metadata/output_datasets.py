"""The outputs of a job, read from the attributes Galaxy exports for the metadata process.

In ``directory`` mode the metadata process only sets metadata on the job's outputs. It
does that on these plain objects instead of importing the outputs into the model, so
that it does not have to import the model and SQLAlchemy. The objects mirror the parts
of :class:`galaxy.model.DatasetInstance` and :class:`galaxy.model.Dataset` that the
metadata process and the datatypes use, as the model import sets them up without an
object store.
"""

import os
from typing import (
    Any,
    TYPE_CHECKING,
)

from galaxy.datatypes.metadata import UnmappedMetadataCollection
from galaxy.schema.states import DatasetState
from galaxy.util import nice_size as format_size

if TYPE_CHECKING:
    from galaxy.datatypes.data import Data
    from galaxy.datatypes.registry import Registry

# The dataset attributes the model store import sets (see DatasetAttributeImportModel).
IMPORTED_DATASET_ATTRIBUTES = (
    "state",
    "external_filename",
    "file_size",
    "object_store_id",
    "total_size",
    "created_from_basename",
    "uuid",
)


class OutputDatasetFile:
    """The file of a job output, in place of :class:`galaxy.model.Dataset`."""

    states = DatasetState
    object_store = None

    def __init__(self, dataset_attrs: dict[str, Any]) -> None:
        self.id = dataset_attrs.get("id")
        self.state: str = DatasetState.NEW
        self.external_filename: str | None = None
        self.file_size: int | None = None
        self.object_store_id: str | None = None
        self.total_size: int | None = None
        self.created_from_basename: str | None = None
        self.uuid: str | None = None
        for attribute in IMPORTED_DATASET_ATTRIBUTES:
            if attribute in dataset_attrs:
                setattr(self, attribute, dataset_attrs[attribute])
        self.external_extra_files_path: str | None = None
        self.deleted = False
        self.purged = False

    @property
    def is_new(self) -> bool:
        return self.state == self.states.NEW

    def get_file_name(self, sync_cache: bool = True, auth: Any = None) -> str:
        if self.purged:
            return ""
        # Without an object store only an external file name locates the file.
        assert self.external_filename, "Object Store has not been initialized"
        return os.path.abspath(self.external_filename)

    @property
    def extra_files_path(self) -> str:
        assert self.external_extra_files_path, "Object Store has not been initialized"
        return os.path.abspath(self.external_extra_files_path)

    @extra_files_path.setter
    def extra_files_path(self, extra_files_path: str | None) -> None:
        self.external_extra_files_path = extra_files_path or None

    def get_size(self, nice_size: bool = False, calculate_size: bool = True) -> int | str:
        size = self.file_size
        if not size and calculate_size:
            assert self.external_filename, "Object Store has not been initialized"
            try:
                size = os.path.getsize(self.external_filename)
            except OSError:
                size = 0
        return format_size(size or 0) if nice_size else (size or 0)

    def has_data(self) -> bool:
        return not self.is_new and self.get_size() > 0


class OutputDataset:
    """A job output, in place of a :class:`galaxy.model.DatasetInstance`."""

    states = DatasetState
    creating_job = None

    def __init__(self, dataset_attrs: dict[str, Any], datatypes_registry: "Registry") -> None:
        self.datatypes_registry = datatypes_registry
        self.id = dataset_attrs["id"]
        self.name = dataset_attrs["name"]
        self.extension = dataset_attrs["extension"]
        self.info = dataset_attrs["info"]
        self.blurb = dataset_attrs["blurb"]
        self.peek = dataset_attrs["peek"]
        self.designation = dataset_attrs["designation"]
        self.visible = dataset_attrs["visible"]
        self.deleted = dataset_attrs.get("deleted", False)
        self.purged = False
        self.tool_version = dataset_attrs["metadata"].get("tool_version")
        self.metadata_deferred = dataset_attrs.get("metadata_deferred", False)
        self.validated_state = "unknown"
        self.validated_state_message: str | None = None
        self.dataset = OutputDatasetFile(dataset_attrs["dataset"])
        for uuid_attribute in ("uuid", "dataset_uuid"):
            if uuid_attribute in dataset_attrs:
                self.dataset.uuid = dataset_attrs[uuid_attribute]
        self._state: str | None = None
        self._metadata = dataset_attrs["metadata"]
        self.metadata = UnmappedMetadataCollection(self)

    @property
    def ext(self) -> str:
        return self.extension

    @property
    def datatype(self) -> "Data":
        return self.datatypes_registry.get_datatype_by_extension_or_default(self.extension)

    @property
    def state(self) -> str:
        return self._state or self.dataset.state

    @state.setter
    def state(self, state: str) -> None:
        if state == self.state:
            return
        if state in (DatasetState.FAILED_METADATA, DatasetState.SETTING_METADATA):
            self._state = state
        else:
            self._state = None
            self.dataset.state = state

    @property
    def dbkey(self) -> str:
        dbkey = self.metadata.dbkey
        if not isinstance(dbkey, list):
            dbkey = [dbkey]
        if dbkey in [[None], []]:
            return "?"
        return dbkey[0]

    @dbkey.setter
    def dbkey(self, value) -> None:
        if "dbkey" in self.datatype.metadata_spec and not isinstance(value, list):
            self.metadata.dbkey = [value]

    @property
    def created_from_basename(self) -> str | None:
        return self.dataset.created_from_basename

    def get_file_name(self, sync_cache: bool = True, auth: Any = None) -> str:
        return self.dataset.get_file_name(sync_cache=sync_cache, auth=auth)

    @property
    def extra_files_path(self) -> str:
        return self.dataset.extra_files_path

    def get_size(self, nice_size: bool = False, calculate_size: bool = True) -> int | str:
        return self.dataset.get_size(nice_size=nice_size, calculate_size=calculate_size)

    def has_data(self) -> bool:
        return self.dataset.has_data()

    def get_mime(self) -> str:
        try:
            return self.datatypes_registry.get_mimetype_by_extension(self.extension.lower())
        except AttributeError:
            # extension is None
            return "data"


class UnsupportedOutputError(Exception):
    """The output needs the model to set its metadata, e.g. because it already has metadata files."""


def load_output_datasets(
    datasets_attrs: list[dict[str, Any]], outputs: dict[str, dict[str, Any]], datatypes_registry: "Registry"
) -> dict[str, OutputDataset]:
    """Return the outputs named in the metadata parameters, by output name.

    Raise :class:`UnsupportedOutputError` for an output this module cannot stand in for.
    """
    attrs_by_key = {(attrs.get("model_class"), attrs.get("id")): attrs for attrs in datasets_attrs}
    output_datasets = {}
    for output_name, output in outputs.items():
        model_class = output.get("model_class", "HistoryDatasetAssociation")
        dataset_attrs = attrs_by_key.get((model_class, output["id"]))
        if dataset_attrs is None or "dataset" not in dataset_attrs:
            raise UnsupportedOutputError(f"No exported dataset attributes for output {output_name}")
        metadata = dataset_attrs.get("metadata")
        if metadata is None or dataset_attrs.get("metadata_deferred"):
            raise UnsupportedOutputError(f"Output {output_name} has deferred metadata")
        if _has_metadata_file(metadata):
            raise UnsupportedOutputError(f"Output {output_name} has metadata files")
        output_datasets[output_name] = OutputDataset(dataset_attrs, datatypes_registry)
    return output_datasets


def _has_metadata_file(value: Any) -> bool:
    if isinstance(value, dict):
        return value.get("model_class") == "MetadataFile" or any(_has_metadata_file(v) for v in value.values())
    if isinstance(value, list):
        return any(_has_metadata_file(v) for v in value)
    return False
