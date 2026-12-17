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

import json
import logging
import os
from typing import (
    Any,
    TYPE_CHECKING,
)

from galaxy.datatypes.metadata import (
    UnmappedMetadataCollection,
    UnmappedMetadataFile,
)
from galaxy.schema.states import (
    DatasetState,
    JobState,
)
from galaxy.util import (
    DATABASE_MAX_STRING_SIZE,
    DATABASE_MAX_STRING_SIZE_PRETTY,
    nice_size as format_size,
    shrink_and_unicodify,
    unicodify,
)
from galaxy.util.json import SafeJsonEncoder

if TYPE_CHECKING:
    from galaxy.datatypes.data import Data
    from galaxy.datatypes.registry import Registry
    from galaxy.objectstore import ObjectStore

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

# The files of a model store, as galaxy.model.store names them.
ATTRS_FILENAME_DATASETS = "datasets_attrs.txt"
ATTRS_FILENAME_JOBS = "jobs_attrs.txt"
ATTRS_FILENAME_IMPLICIT_COLLECTION_JOBS = "implicit_collection_jobs_attrs.txt"
ATTRS_FILENAME_COLLECTIONS = "collections_attrs.txt"
ATTRS_FILENAME_EXPORT = "export_attrs.txt"
ATTRS_FILENAME_LIBRARIES = "libraries_attrs.txt"
ATTRS_FILENAME_LIBRARY_FOLDERS = "library_folders_attrs.txt"
ATTRS_FILENAME_INVOCATIONS = "invocation_attrs.txt"
ATTRS_FILENAME_CONVERSIONS = "implicit_dataset_conversions.txt"
GALAXY_EXPORT_VERSION = "2"

json_encoder = SafeJsonEncoder(sort_keys=True)


class OutputDatasetFile:
    """The file of a job output, in place of :class:`galaxy.model.Dataset`."""

    states = DatasetState

    def __init__(self, dataset_attrs: dict[str, Any], object_store: "ObjectStore | None" = None) -> None:
        self.object_store = object_store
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
        # Like the import, which does not set the other attributes.
        self._extra_files_path: str | None = None
        self.external_extra_files_path: str | None = None
        self.deleted = False
        self.purged = False
        # The import attaches them again from the exported attributes.
        self.hashes: list[dict[str, Any]] = dataset_attrs.get("hashes", [])
        self.sources: list[dict[str, Any]] = dataset_attrs.get("sources", [])

    @property
    def is_new(self) -> bool:
        return self.state == self.states.NEW

    def _assert_object_store_set(self) -> "ObjectStore":
        assert self.object_store is not None, "Object Store has not been initialized"
        return self.object_store

    def get_file_name(self, sync_cache: bool = True, auth: Any = None) -> str:
        if self.purged:
            log.warning(f"Attempt to get file name of purged dataset {self.id}")
            return ""
        if not self.external_filename:
            object_store = self._assert_object_store_set()
            if object_store.exists(self):
                file_name = object_store.get_filename(self, sync_cache=sync_cache, auth=auth)
            else:
                file_name = ""
            if not file_name and self.state not in (self.states.NEW, self.states.QUEUED):
                # Queued datasets can be assigned an object store and have a filename, but they aren't guaranteed to.
                # Anything after queued should have a file name.
                log.warning(f"Failed to determine file name for dataset {self.id} in state {self.state}")
            return file_name
        return os.path.abspath(self.external_filename)

    @property
    def extra_files_path(self) -> str:
        if not self.external_extra_files_path:
            object_store = self._assert_object_store_set()
            if object_store.exists(self, dir_only=True, extra_dir=self._extra_files_rel_path):
                return object_store.get_filename(self, dir_only=True, extra_dir=self._extra_files_rel_path)
            return object_store.construct_path(self, dir_only=True, extra_dir=self._extra_files_rel_path, in_cache=True)
        return os.path.abspath(self.external_extra_files_path)

    @extra_files_path.setter
    def extra_files_path(self, extra_files_path: str | None) -> None:
        self.external_extra_files_path = extra_files_path or None

    def extra_files_path_exists(self) -> bool:
        return self._assert_object_store_set().exists(self, extra_dir=self._extra_files_rel_path, dir_only=True)

    @property
    def store_by(self) -> str | None:
        return self._assert_object_store_set().get_store_by(self)

    def extra_files_path_name_from(self, object_store: "ObjectStore") -> str | None:
        if (store_by := self.store_by) is not None:
            return f"dataset_{getattr(self, store_by)}_files"
        return None

    @property
    def extra_files_path_name(self) -> str | None:
        return self.extra_files_path_name_from(self._assert_object_store_set())

    @property
    def _extra_files_rel_path(self) -> str | None:
        return self._extra_files_path or self.extra_files_path_name

    def _calculate_size(self) -> int:
        if self.external_filename:
            try:
                return os.path.getsize(self.external_filename)
            except OSError:
                return 0
        return self._assert_object_store_set().size(self)

    def get_size(self, nice_size: bool = False, calculate_size: bool = True) -> int | str:
        if self.file_size:
            return format_size(self.file_size) if nice_size else self.file_size
        elif calculate_size:
            size = self._calculate_size()
            return format_size(size) if nice_size else size
        return self.file_size or 0

    def set_size(self, no_extra_files: bool = False) -> None:
        if not self.file_size:
            self.file_size = self._calculate_size()
            if no_extra_files:
                self.total_size = self.file_size

    def set_total_size(self) -> int:
        if self.file_size is None:
            self.set_size()
        self.total_size = self.file_size or 0
        if (rel_path := self._extra_files_rel_path) is not None:
            if self._assert_object_store_set().exists(self, extra_dir=rel_path, dir_only=True):
                for root, _, files in os.walk(self.extra_files_path):
                    self.total_size += sum(
                        os.path.getsize(os.path.join(root, file))
                        for file in files
                        if os.path.exists(os.path.join(root, file))
                    )
        return self.total_size

    def has_data(self) -> bool:
        return not self.is_new and self.get_size() > 0

    def serialize(self) -> dict[str, Any]:
        """Return the attributes of the dataset, as ``Dataset.serialize`` exports them for editing."""
        return {
            "model_class": "Dataset",
            "state": self.state,
            "deleted": self.deleted,
            "purged": self.purged,
            "external_filename": self.external_filename,
            "_extra_files_path": self._extra_files_path,
            "file_size": int(self.file_size) if self.file_size is not None else None,
            "object_store_id": self.object_store_id,
            "total_size": int(self.total_size) if self.total_size is not None else None,
            "created_from_basename": self.created_from_basename,
            "uuid": str(self.uuid or "") or None,
            "hashes": self.hashes,
            "sources": self.sources,
            "id": self.id,
        }


class OutputDataset:
    """A job output, in place of a :class:`galaxy.model.DatasetInstance`."""

    states = DatasetState
    creating_job = None

    def __init__(
        self,
        dataset_attrs: dict[str, Any],
        datatypes_registry: "Registry",
        object_store: "ObjectStore | None" = None,
    ) -> None:
        self.datatypes_registry = datatypes_registry
        self._attrs = dataset_attrs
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
        self.dataset = OutputDatasetFile(dataset_attrs["dataset"], object_store)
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

    @created_from_basename.setter
    def created_from_basename(self, created_from_basename: str | None) -> None:
        if self.dataset.created_from_basename is not None:
            raise Exception("Underlying dataset already has a created_from_basename set.")
        self.dataset.created_from_basename = created_from_basename

    def get_file_name(self, sync_cache: bool = True, auth: Any = None) -> str:
        return self.dataset.get_file_name(sync_cache=sync_cache, auth=auth)

    @property
    def extra_files_path(self) -> str:
        return self.dataset.extra_files_path

    def extra_files_path_exists(self) -> bool:
        return self.dataset.extra_files_path_exists()

    def get_size(self, nice_size: bool = False, calculate_size: bool = True) -> int | str:
        return self.dataset.get_size(nice_size=nice_size, calculate_size=calculate_size)

    def set_size(self, **kwds) -> None:
        self.dataset.set_size(**kwds)

    def set_total_size(self) -> int:
        return self.dataset.set_total_size()

    def has_data(self) -> bool:
        return self.dataset.has_data()

    def get_mime(self) -> str:
        try:
            return self.datatypes_registry.get_mimetype_by_extension(self.extension.lower())
        except AttributeError:
            # extension is None
            return "data"

    def set_peek(self, line_count=None, **kwd):
        try:
            # Certain datatype's set_peek methods contain a line_count argument
            return self.datatype.set_peek(self, line_count=line_count, **kwd)
        except TypeError:
            # ... and others don't
            return self.datatype.set_peek(self, **kwd)
        except Exception:
            # Never fail peek setting, but do log exception so datatype logic can be fixed
            log.exception("Setting peek failed")

    def serialize(self) -> dict[str, Any]:
        """Return the attributes of the output, as ``HistoryDatasetAssociation.serialize`` exports them for editing.

        Attributes the metadata process doesn't change, which Galaxy does not import for an output, are
        exported as Galaxy exported them for the job.
        """
        return {
            **self._attrs,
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
            "deleted": self.deleted,
            "visible": self.visible,
            "dataset_uuid": str(self.dataset.uuid) if self.dataset.uuid else None,
            "validated_state": self.validated_state,
            "validated_state_message": self.validated_state_message,
            "state": self.state,
            "tool_version": self.tool_version,
            "dataset": self.dataset.serialize(),
        }


class OutputJob:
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

    def set_streams(self, tool_stdout, tool_stderr, job_stdout=None, job_stderr=None, job_messages=None) -> None:
        def shrink(what, stream):
            if stream and len(stream) > DATABASE_MAX_STRING_SIZE:
                log.info(
                    "%s for %s %d is greater than %s, only a portion will be logged to database",
                    what,
                    type(self),
                    self.id,
                    DATABASE_MAX_STRING_SIZE_PRETTY,
                )
            return shrink_and_unicodify(stream)

        self.tool_stdout = shrink("tool_stdout", tool_stdout)
        self.tool_stderr = shrink("tool_stderr", tool_stderr)
        self.job_stdout = shrink("job_stdout", job_stdout) if job_stdout is not None else None
        self.job_stderr = shrink("job_stderr", job_stderr) if job_stderr is not None else None
        if job_messages is not None:
            self.job_messages = job_messages

    def serialize(self) -> dict[str, Any]:
        """Return the attributes of the job, as ``Job.serialize`` exports them with the job's inputs and outputs."""
        return {
            **self._attrs,
            "state": self.state,
            "command_line": self.command_line,
            "traceback": self.traceback,
            "tool_stdout": self.tool_stdout,
            "tool_stderr": self.tool_stderr,
            "job_stdout": self.job_stdout,
            "job_stderr": self.job_stderr,
            "job_messages": self.job_messages,
        }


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
        self.export_directory = export_directory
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
        files: dict[str, Any] = {
            ATTRS_FILENAME_DATASETS: datasets_attrs,
            f"{ATTRS_FILENAME_DATASETS}.provenance": [],
            ATTRS_FILENAME_LIBRARIES: [],
            ATTRS_FILENAME_LIBRARY_FOLDERS: [],
            ATTRS_FILENAME_COLLECTIONS: [],
            ATTRS_FILENAME_CONVERSIONS: [],
            ATTRS_FILENAME_JOBS: jobs_attrs,
            ATTRS_FILENAME_IMPLICIT_COLLECTION_JOBS: [],
        }
        for file_name, attrs in files.items():
            with open(os.path.join(self.export_directory, file_name), "w") as out:
                out.write(json_encoder.encode(attrs))
        with open(os.path.join(self.export_directory, ATTRS_FILENAME_INVOCATIONS), "w") as out:
            json.dump([], out)
        with open(os.path.join(self.export_directory, ATTRS_FILENAME_EXPORT), "w") as out:
            json.dump({"galaxy_export_version": GALAXY_EXPORT_VERSION}, out)


class UnsupportedOutputError(Exception):
    """The output needs the model to set its metadata, e.g. because it already has metadata files."""


def load_output_datasets(
    datasets_attrs: list[dict[str, Any]],
    outputs: dict[str, dict[str, Any]],
    datatypes_registry: "Registry",
    object_store: "ObjectStore | None" = None,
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
        output_datasets[output_name] = OutputDataset(dataset_attrs, datatypes_registry, object_store)
    return output_datasets


def _has_metadata_file(value: Any) -> bool:
    if isinstance(value, dict):
        return value.get("model_class") == "MetadataFile" or any(_has_metadata_file(v) for v in value.values())
    if isinstance(value, list):
        return any(_has_metadata_file(v) for v in value)
    return False
