"""The outputs of a job, read from the attributes Galaxy exports for the metadata process.

The metadata process sets metadata on these plain objects instead of importing the
outputs into the model, so that it does not have to import the model and SQLAlchemy.
The objects mirror the parts of :class:`galaxy.model.DatasetInstance`,
:class:`galaxy.model.Dataset` and :class:`galaxy.model.Job` that the metadata process
and the datatypes use, as the model import sets them up.

In ``directory`` mode the outputs have no object store, and only their metadata is
written back. With extended metadata they are in the job's object store, and they
are written back with the job as the model store Galaxy imports, as
:class:`galaxy.model.store.DirectoryModelExportStore` writes them for the model objects.
"""

import logging
import os
from decimal import Decimal
from typing import (
    Any,
    cast,
    ClassVar,
    Literal,
    overload,
    TYPE_CHECKING,
)

from galaxy.datatypes.metadata import (
    UnmappedMetadataCollection,
    UnmappedMetadataFile,
)
from galaxy.objectstore.dataset_files import DatasetFiles
from galaxy.schema.states import (
    DatasetState,
    JobState,
)
from galaxy.tool_util.job_streams import JobStreams
from galaxy.util import (
    nice_size as format_size,
    unicodify,
)
from galaxy.util.model_store_directory import (
    ATTRS_FILENAME_COLLECTIONS,
    ATTRS_FILENAME_CONVERSIONS,
    ATTRS_FILENAME_DATASETS,
    ATTRS_FILENAME_DATASETS_PROVENANCE,
    ATTRS_FILENAME_IMPLICIT_COLLECTION_JOBS,
    ATTRS_FILENAME_INVOCATIONS,
    ATTRS_FILENAME_JOBS,
    ATTRS_FILENAME_LIBRARIES,
    ATTRS_FILENAME_LIBRARY_FOLDERS,
    DatasetEditAttrs,
    DatasetInstanceEditAttrs,
    JobEditAttrs,
    ModelStoreDirectory,
)

if TYPE_CHECKING:
    from galaxy.datatypes.data import Data
    from galaxy.datatypes.protocols import DatasetProtocol
    from galaxy.datatypes.registry import Registry
    from galaxy.objectstore import BaseObjectStore

log = logging.getLogger(__name__)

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


class OutputDatasetFile(DatasetFiles):
    """The file of a job output, in place of :class:`galaxy.model.Dataset`."""

    states = DatasetState
    # Like galaxy.model.Dataset, all datasets of the process are in one object store.
    object_store: ClassVar["BaseObjectStore | None"] = None

    def __init__(self, dataset_attrs: dict[str, Any]) -> None:
        self.id = dataset_attrs["id"]
        self.state: str | None = DatasetState.NEW
        self.external_filename: str | None = None
        self.file_size = None
        self.object_store_id: str | None = None
        self.total_size = None
        self.created_from_basename: str | None = None
        self.uuid: str | None = None
        for attribute in IMPORTED_DATASET_ATTRIBUTES:
            if attribute in dataset_attrs:
                setattr(self, attribute, dataset_attrs[attribute])
        # Like the import, which does not set the other attributes.
        self._extra_files_path: str | None = None
        self.external_extra_files_path: str | None = None
        self.deleted = False
        self.purged = False
        # The import attaches them again from the exported attributes.
        self.hashes: list[dict[str, Any]] = dataset_attrs.get("hashes", [])
        self.sources: list[dict[str, Any]] = dataset_attrs.get("sources", [])

    def serialize(self) -> DatasetEditAttrs:
        """Return the attributes of the dataset that Galaxy imports for an output."""
        return {
            "id": self.id,
            "state": self.state,
            "external_filename": self.external_filename,
            "file_size": int(self.file_size) if self.file_size is not None else None,
            "object_store_id": self.object_store_id,
            "total_size": int(self.total_size) if self.total_size is not None else None,
            "created_from_basename": self.created_from_basename,
            "uuid": str(self.uuid or "") or None,
            "hashes": self.hashes,
            "sources": self.sources,
        }


class OutputDataset:
    """A job output, in place of a :class:`galaxy.model.DatasetInstance`."""

    states = DatasetState
    creating_job = None

    def __init__(
        self,
        dataset_attrs: dict[str, Any],
        datatypes_registry: "Registry",
    ) -> None:
        self.datatypes_registry = datatypes_registry
        self._attrs = dataset_attrs
        self.id = dataset_attrs["id"]
        self.name = dataset_attrs["name"]
        self.extension: str = dataset_attrs["extension"]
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
    def state(self) -> str | None:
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
        first_dbkey: str = dbkey[0]
        return first_dbkey

    @dbkey.setter
    def dbkey(self, value: str | list[str]) -> None:
        if "dbkey" in self.datatype.metadata_spec and not isinstance(value, list):
            self.metadata.dbkey = [value]

    @property
    def created_from_basename(self) -> str | None:
        return self.dataset.created_from_basename

    @created_from_basename.setter
    def created_from_basename(self, created_from_basename: str | None) -> None:
        if self.dataset.created_from_basename is not None:
            raise Exception("Underlying dataset already has a created_from_basename set.")
        self.dataset.created_from_basename = created_from_basename

    def get_file_name(self, sync_cache: bool = True, auth: Any = None) -> str:
        return self.dataset.get_file_name(sync_cache=sync_cache, auth=auth)

    @property
    def extra_files_path(self) -> str:
        extra_files_path: str = self.dataset.extra_files_path
        return extra_files_path

    def extra_files_path_exists(self) -> bool:
        return self.dataset.extra_files_path_exists()

    @overload
    def get_size(self, nice_size: Literal[False] = False, calculate_size: bool = True) -> int: ...

    @overload
    def get_size(self, nice_size: Literal[True], calculate_size: bool = True) -> str: ...

    def get_size(self, nice_size: bool = False, calculate_size: bool = True) -> int | str:
        size = self.dataset.get_size(calculate_size=calculate_size)
        return format_size(size) if nice_size else size

    def set_size(self, no_extra_files: bool = False) -> None:
        self.dataset.set_size(no_extra_files=no_extra_files)

    def set_total_size(self) -> "Decimal | int":
        return self.dataset.set_total_size()

    def has_data(self) -> bool:
        return self.dataset.has_data()

    def get_mime(self) -> str:
        try:
            mimetype: str = self.datatypes_registry.get_mimetype_by_extension(self.extension.lower())
            return mimetype
        except AttributeError:
            # extension is None
            return "data"

    def set_peek(self, line_count: int | None = None, **kwd: Any) -> None:
        # The datatypes only convert a dataset when they display it, not when they set its peek.
        dataset = cast("DatasetProtocol", self)
        try:
            # Certain datatype's set_peek methods contain a line_count argument
            return self.datatype.set_peek(dataset, line_count=line_count, **kwd)
        except TypeError:
            # ... and others don't
            return self.datatype.set_peek(dataset, **kwd)
        except Exception:
            # Never fail peek setting, but do log exception so datatype logic can be fixed
            log.exception("Setting peek failed")

    def serialize(self) -> dict[str, Any]:
        """Return the attributes of the output, as ``HistoryDatasetAssociation.serialize`` exports them for editing.

        Attributes the metadata process doesn't change, which Galaxy does not import for an output, are
        exported as Galaxy exported them for the job.
        """
        edited: DatasetInstanceEditAttrs = {
            "model_class": "HistoryDatasetAssociation",
            "id": self.id,
            "name": unicodify(self.name),
            "info": unicodify(self.info),
            "blurb": self.blurb,
            "peek": self.peek,
            "extension": self.extension,
            "metadata": {
                name: value.serialize() if isinstance(value, UnmappedMetadataFile) else value
                for name, value in self.metadata.items()
            },
            "designation": self.designation,
            "visible": self.visible,
            "validated_state": self.validated_state,
            "validated_state_message": self.validated_state_message,
            "tool_version": self.tool_version,
            "dataset": self.dataset.serialize(),
        }
        return {
            **self._attrs,
            "deleted": self.deleted,
            "dataset_uuid": str(self.dataset.uuid) if self.dataset.uuid else None,
            "state": self.state,
            **edited,
        }


class OutputJob(JobStreams):
    """The job of the outputs, in place of a :class:`galaxy.model.Job`."""

    states = JobState

    def __init__(
        self,
        job_attrs: dict[str, Any],
        datasets_attrs: list[dict[str, Any]],
        collections_attrs: list[dict[str, Any]],
    ) -> None:
        job_attrs = _with_imported_job_io(job_attrs, datasets_attrs, collections_attrs)
        self._attrs = job_attrs
        self.id = job_attrs["id"]
        self.state = job_attrs["state"]
        self.command_line: str | None = job_attrs.get("command_line")
        self.traceback: str | None = job_attrs.get("traceback")
        self.tool_stdout: str | None = job_attrs.get("tool_stdout")
        self.tool_stderr: str | None = job_attrs.get("tool_stderr")
        self.job_stdout: str | None = job_attrs.get("job_stdout")
        self.job_stderr: str | None = job_attrs.get("job_stderr")
        self.job_messages: list[Any] | None = job_attrs.get("job_messages")
        # The ids of the job's outputs, by output name.
        self.output_dataset_mapping: dict[str, list[int]] = job_attrs.get("output_dataset_mapping") or {}

    def serialize(self) -> dict[str, Any]:
        """Return the attributes of the job, as ``Job.serialize`` exports them with the job's inputs and outputs."""
        edited: JobEditAttrs = {
            "id": self.id,
            "state": self.state,
            "command_line": self.command_line,
            "traceback": self.traceback,
            "tool_stdout": self.tool_stdout,
            "tool_stderr": self.tool_stderr,
            "job_stdout": self.job_stdout,
            "job_stderr": self.job_stderr,
            "job_messages": self.job_messages,
        }
        return {**self._attrs, **edited}


def _with_imported_job_io(
    job_attrs: dict[str, Any], datasets_attrs: list[dict[str, Any]], collections_attrs: list[dict[str, Any]]
) -> dict[str, Any]:
    """Return the attributes of the job with the inputs and outputs that importing them connects to the job.

    Importing the attributes Galaxy exports at job setup connects the history datasets and
    collections that the export includes. It does not connect collection elements, which it
    finds by encoded id only, or implicitly created output collections.
    """
    hda_ids = {
        attrs["id"]
        for attrs in datasets_attrs
        if attrs.get("model_class") == "HistoryDatasetAssociation" and "id" in attrs
    }
    hdca_ids = {
        attrs["id"]
        for attrs in collections_attrs
        if attrs.get("model_class") == "HistoryDatasetCollectionAssociation" and "id" in attrs
    }

    def connected(mapping_name: str, ids: set[int]) -> dict[str, list[int]]:
        mapping = {
            name: [key for key in keys if isinstance(key, int) and key in ids]
            for name, keys in (job_attrs.get(mapping_name) or {}).items()
        }
        return {name: keys for name, keys in mapping.items() if keys}

    return {
        **job_attrs,
        "input_dataset_mapping": connected("input_dataset_mapping", hda_ids),
        "input_dataset_collection_mapping": connected("input_dataset_collection_mapping", hdca_ids),
        "input_dataset_collection_element_mapping": {},
        "output_dataset_mapping": connected("output_dataset_mapping", hda_ids),
        "output_dataset_collection_mapping": connected("output_dataset_collection_mapping", hdca_ids),
        "implicit_output_dataset_collection_mapping": {},
    }


class OutputsExportStore:
    """Write the outputs and their job as the model store Galaxy imports after the job."""

    def __init__(self, export_directory: str, job: OutputJob) -> None:
        os.makedirs(export_directory, exist_ok=True)
        self.directory = ModelStoreDirectory(export_directory)
        self.job = job
        self.included_datasets: dict[int, OutputDataset] = {}

    def add_dataset(self, dataset: OutputDataset) -> None:
        self.included_datasets[id(dataset)] = dataset

    def push_metadata_files(self) -> None:
        for dataset in self.included_datasets.values():
            for metadata_element in dataset.metadata.values():
                if isinstance(metadata_element, UnmappedMetadataFile):
                    # The file is already at its object store path.
                    metadata_element.update_from_file(None)

    def finalize(self) -> None:
        datasets_attrs = [dataset.serialize() for dataset in self.included_datasets.values()]
        # Like DirectoryModelExportStore, export the job if it created one of the datasets.
        output_ids = {output_id for output_ids in self.job.output_dataset_mapping.values() for output_id in output_ids}
        jobs_attrs = [self.job.serialize()] if any(attrs["id"] in output_ids for attrs in datasets_attrs) else []
        # The files DirectoryModelExportStore writes for the outputs of a job.
        files: dict[str, list[dict[str, Any]]] = {
            ATTRS_FILENAME_DATASETS: datasets_attrs,
            ATTRS_FILENAME_DATASETS_PROVENANCE: [],
            ATTRS_FILENAME_LIBRARIES: [],
            ATTRS_FILENAME_LIBRARY_FOLDERS: [],
            ATTRS_FILENAME_COLLECTIONS: [],
            ATTRS_FILENAME_CONVERSIONS: [],
            ATTRS_FILENAME_JOBS: jobs_attrs,
            ATTRS_FILENAME_IMPLICIT_COLLECTION_JOBS: [],
            ATTRS_FILENAME_INVOCATIONS: [],
        }
        for file_name, attrs in files.items():
            self.directory.write(file_name, attrs)
        self.directory.write_export_attrs()


class UnsupportedOutputError(Exception):
    """The output needs the model to set its metadata, e.g. because it already has metadata files."""


def load_output_datasets(
    datasets_attrs: list[dict[str, Any]],
    outputs: dict[str, dict[str, Any]],
    datatypes_registry: "Registry",
    object_store: "BaseObjectStore | None" = None,
) -> dict[str, OutputDataset]:
    """Return the outputs named in the metadata parameters, by output name.

    Raise :class:`UnsupportedOutputError` for an output this module cannot stand in for.
    """
    OutputDatasetFile.object_store = object_store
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
