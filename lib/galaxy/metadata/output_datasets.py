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

import copy
import logging
import os
from decimal import Decimal
from typing import (
    Any,
    cast,
    ClassVar,
    Generic,
    overload,
    Self,
    TYPE_CHECKING,
    TypeVar,
)

from galaxy.datatypes.dataset_instance import UsesDatasetAndDatatype
from galaxy.datatypes.metadata import (
    MetadataCollection,
    UnmappedMetadataFile,
)
from galaxy.job_execution.dataset_discovery import UnusedPermissionProvider
from galaxy.job_execution.output_collect import (
    BaseJobContext,
    MetadataProcessJobContext,
)
from galaxy.objectstore.dataset_files import DatasetFiles
from galaxy.schema.states import (
    DatasetState,
    JobState,
)
from galaxy.tool_util.job_streams import JobStreams
from galaxy.tool_util.output_checker import AnyJobMessage
from galaxy.tool_util.provided_metadata import BaseToolProvidedMetadata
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
    DatasetHashEditAttrs,
    DatasetSourceEditAttrs,
    ModelStoreDirectory,
)

if TYPE_CHECKING:
    from galaxy.datatypes.registry import Registry
    from galaxy.objectstore import BaseObjectStore

log = logging.getLogger(__name__)

T = TypeVar("T")

_REQUIRED: Any = object()


class ExportedAttribute(Generic[T]):
    """An attribute of a stand-in that is kept in the attributes Galaxy exported for it.

    Setting it changes them, so the stand-in writes them back as they are, and Galaxy imports what
    the metadata process changed along with the rest. Without a default, the attribute must have
    been exported.
    """

    def __init__(self, default: T = _REQUIRED) -> None:
        self.default = default

    def __set_name__(self, owner: type, name: str) -> None:
        self.name = name

    @overload
    def __get__(self, stand_in: None, owner: type | None = None) -> Self: ...

    @overload
    def __get__(self, stand_in: object, owner: type | None = None) -> T: ...

    def __get__(self, stand_in: Any, owner: type | None = None) -> Any:
        if stand_in is None:
            return self
        if self.name in stand_in._attrs or self.default is _REQUIRED:
            return stand_in._attrs[self.name]
        return copy.copy(self.default)

    def __set__(self, stand_in: Any, value: T) -> None:
        stand_in._attrs[self.name] = value


class OutputDatasetFile(DatasetFiles):
    """The file of a job output, in place of :class:`galaxy.model.Dataset`."""

    states = DatasetState
    # Like galaxy.model.Dataset, all datasets of the process are in one object store.
    object_store: ClassVar["BaseObjectStore | None"] = None

    # The attributes Galaxy imports, DatasetEditAttrs.
    id = ExportedAttribute[int]()
    state = ExportedAttribute[str | None](DatasetState.NEW)
    external_filename = ExportedAttribute[str | None](None)
    file_size = ExportedAttribute[Decimal | None](None)
    object_store_id = ExportedAttribute[str | None](None)
    total_size = ExportedAttribute[Decimal | int | None](None)
    created_from_basename = ExportedAttribute[str | None](None)
    uuid = ExportedAttribute[str | None](None)
    hashes = ExportedAttribute[list[DatasetHashEditAttrs]]([])
    sources = ExportedAttribute[list[DatasetSourceEditAttrs]]([])

    def __init__(self, dataset_attrs: dict[str, Any]) -> None:
        # Galaxy exports more, which it does not import.
        self._attrs = {key: value for key, value in dataset_attrs.items() if key in DatasetEditAttrs.__annotations__}
        self._extra_files_path: str | None = None
        self.external_extra_files_path: str | None = None
        self.deleted = False
        self.purged = False

    def serialize(self) -> DatasetEditAttrs:
        """Return the attributes of the dataset that Galaxy imports for an output."""
        # set_size measures the sizes as Decimal, as the model stores them.
        sizes = {name: int(size) for name in ("file_size", "total_size") if (size := self._attrs.get(name)) is not None}
        return cast(DatasetEditAttrs, {**self._attrs, **sizes})


class OutputDataset(UsesDatasetAndDatatype):
    """A job output, in place of a :class:`galaxy.model.DatasetInstance`."""

    states = DatasetState
    creating_job = None

    id = ExportedAttribute[int]()
    name = ExportedAttribute[str | None]()
    extension = ExportedAttribute[str]()
    info = ExportedAttribute[str | None]()
    blurb = ExportedAttribute[str | None]()
    peek = ExportedAttribute[str | None]()
    designation = ExportedAttribute[str | None]()
    visible = ExportedAttribute[bool | None]()
    deleted = ExportedAttribute[bool](False)
    metadata_deferred = ExportedAttribute[bool](False)
    tool_version = ExportedAttribute[str | None](None)
    validated_state = ExportedAttribute[str]()
    validated_state_message = ExportedAttribute[str | None](None)

    def __init__(self, dataset_attrs: dict[str, Any], datatypes_registry: "Registry") -> None:
        self._attrs = dict(dataset_attrs)
        self._datatypes_registry = datatypes_registry
        self._metadata = dataset_attrs["metadata"]
        # Galaxy's import creates the instance of an output with these, and the model's defaults.
        self.tool_version = self._metadata.get("tool_version")
        self.validated_state = "unknown"
        self.validated_state_message = None
        self.purged = False
        self.dataset: OutputDatasetFile = OutputDatasetFile(dataset_attrs["dataset"])
        for uuid_attribute in ("uuid", "dataset_uuid"):
            if uuid_attribute in dataset_attrs:
                self.dataset.uuid = dataset_attrs[uuid_attribute]
        self._state: str | None = None
        self.metadata = MetadataCollection(self)

    @property
    def datatypes_registry(self) -> "Registry":
        return self._datatypes_registry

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

    def get_file_name(self, sync_cache: bool = True, auth: Any = None) -> str:
        return self.dataset.get_file_name(sync_cache=sync_cache, auth=auth)

    def serialize(self) -> dict[str, Any]:
        """Return the attributes of the output, as ``HistoryDatasetAssociation.serialize`` exports them for editing."""
        return {
            **self._attrs,
            "state": self.state,
            "dataset_uuid": str(self.dataset.uuid) if self.dataset.uuid else None,
            "metadata": {
                name: value.serialize() if isinstance(value, UnmappedMetadataFile) else value
                for name, value in self.metadata.items()
            },
            "dataset": self.dataset.serialize(),
        }


class OutputJob(JobStreams):
    """The job of the outputs, in place of a :class:`galaxy.model.Job`."""

    states = JobState

    id = ExportedAttribute[int]()
    state = ExportedAttribute[str]()
    command_line = ExportedAttribute[str | None](None)
    traceback = ExportedAttribute[str | None](None)
    tool_stdout = ExportedAttribute[str | None](None)
    tool_stderr = ExportedAttribute[str | None](None)
    job_stdout = ExportedAttribute[str | None](None)
    job_stderr = ExportedAttribute[str | None](None)
    job_messages = ExportedAttribute[list[AnyJobMessage] | None](None)
    object_store_id = ExportedAttribute[str | None](None)
    # The ids of the job's outputs, by output name.
    output_dataset_mapping = ExportedAttribute[dict[str, list[int]]]()
    # Galaxy does not export them, so its import leaves them unset.
    object_store_id_overrides: dict[str, str | None] | None = None

    def __init__(
        self,
        job_attrs: dict[str, Any],
        datasets_attrs: list[dict[str, Any]],
        collections_attrs: list[dict[str, Any]],
    ) -> None:
        self._attrs = _with_imported_job_io(job_attrs, datasets_attrs, collections_attrs)

    def serialize(self) -> dict[str, Any]:
        """Return the attributes of the job, as ``Job.serialize`` exports them with the job's inputs and outputs."""
        return dict(self._attrs)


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

    def finalize(self, export_job: bool = False) -> None:
        """Write the model store, with the job if it created one of the datasets or ``export_job`` is set."""
        datasets_attrs = [dataset.serialize() for dataset in self.included_datasets.values()]
        # Like DirectoryModelExportStore, export the job if it created one of the datasets.
        output_ids = {output_id for output_ids in self.job.output_dataset_mapping.values() for output_id in output_ids}
        if not export_job:
            export_job = any(attrs["id"] in output_ids for attrs in datasets_attrs)
        jobs_attrs = [self.job.serialize()] if export_job else []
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


class OutputsJobContext(MetadataProcessJobContext, BaseJobContext):
    """The job context the metadata process discovers outputs with, without the model.

    It fills in the outputs Galaxy created before the job for the datasets the job lists in
    its galaxy.json, as a data fetch job does. It creates no datasets or collections:
    :func:`galaxy.metadata.set_metadata.load_job_outputs` leaves jobs that need that to the model.
    """

    export_store: "OutputsExportStore"

    def __init__(
        self,
        metadata_params: dict[str, Any],
        tool_provided_metadata: BaseToolProvidedMetadata,
        outputs: dict[str, OutputDataset],
        job: OutputJob,
        export_store: "OutputsExportStore",
        object_store: "BaseObjectStore",
        datatypes_registry: "Registry",
        working_directory: str,
        final_job_state: JobState,
    ) -> None:
        self._init_from_metadata_params(
            metadata_params, tool_provided_metadata, final_job_state, metadata_params.get("max_discovered_files"), job
        )
        self._outputs_by_id = {output.id: output for output in outputs.values()}
        self._datatypes_registry = datatypes_registry
        self.export_store = export_store
        self._object_store = object_store
        self._permission_provider = UnusedPermissionProvider()
        self.job_working_directory = working_directory

    @property
    def datatypes_registry(self) -> "Registry":
        return self._datatypes_registry

    def get_hda(self, object_id: int) -> OutputDataset | None:
        return self._outputs_by_id.get(object_id)

    def new_dataset_source(self, source_dict: dict[str, Any]) -> DatasetSourceEditAttrs:
        return {
            "source_uri": source_dict["source_uri"],
            "transform": source_dict.get("transform"),
            "requested_transform": source_dict.get("requested_transform"),
            "extra_files_path": None,
            "hashes": [],
        }

    def new_dataset_hash(self, hash_dict: dict[str, Any]) -> DatasetHashEditAttrs:
        return {
            "hash_function": hash_dict["hash_function"],
            "hash_value": hash_dict["hash_value"],
            "extra_files_path": None,
        }

    def new_history_dataset(
        self, extension: str, designation: Any, visible: Any, dbkey: Any, creating_job_id: Any
    ) -> Any:
        raise NotImplementedError("Creating datasets needs the model")

    def new_library_dataset(self, library_folder: Any, name: Any, extension: str, dbkey: Any) -> Any:
        raise NotImplementedError("Creating datasets needs the model")

    def create_hdca(self, name: str, structure: Any) -> Any:
        raise NotImplementedError("Creating collections needs the model")

    def get_hdca(self, object_id: Any) -> Any:
        raise NotImplementedError("Populating collections needs the model")

    def get_library_folder(self, destination: dict[str, Any]) -> Any:
        raise NotImplementedError("Populating library folders needs the model")

    def create_library_folder(self, parent_folder: Any, name: str, description: str) -> Any:
        raise NotImplementedError("Creating library folders needs the model")

    def add_library_dataset_to_folder(self, library_folder: Any, ld: Any) -> None:
        raise NotImplementedError("Populating library folders needs the model")

    @property
    def tag_handler(self) -> Any:
        raise NotImplementedError("Tagging datasets needs the model")

    @property
    def user(self) -> None:
        return None

    @property
    def sa_session(self) -> None:
        return None

    @property
    def permission_provider(self) -> UnusedPermissionProvider:
        return self._permission_provider

    @property
    def object_store(self) -> "BaseObjectStore":
        return self._object_store

    @property
    def flush_per_n_datasets(self) -> None:
        return None

    def add_datasets_to_history(self, datasets: list[Any], for_output_dataset: Any = None) -> None:
        for dataset in datasets:
            self.export_store.add_dataset(dataset)

    def persist_object(self, obj: Any) -> None:
        """The datasets are written to the model store when it is finalized."""

    def flush(self) -> None:
        """There is no database to flush."""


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
