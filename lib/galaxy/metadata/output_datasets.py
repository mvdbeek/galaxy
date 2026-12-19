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
    ClassVar,
    Generic,
    overload,
    Self,
    TYPE_CHECKING,
    TypeVar,
)
from uuid import uuid4

from galaxy.datatypes.dataset_instance import UsesDatasetAndDatatype
from galaxy.datatypes.metadata import (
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
from galaxy.util import listify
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
    job_output_associations_attrs,
    ModelStoreDirectory,
)
from galaxy.util.model_store_serialization import (
    IdEncoder,
    SerializationOptions,
    serialize_dataset,
    serialize_dataset_hash,
    serialize_dataset_source,
    serialize_dataset_source_hash,
    serialize_history_dataset,
    serialize_metadata,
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


class OutputDatasetHash:
    """A hash of the file of a job output, in place of :class:`galaxy.model.DatasetHash`."""

    def __init__(
        self, hash_function: str, hash_value: str, extra_files_path: str | None = None, id: int | None = None
    ) -> None:
        self.id = id
        self.hash_function = hash_function
        self.hash_value = hash_value
        self.extra_files_path = extra_files_path

    @classmethod
    def from_attrs(cls, attrs: dict[str, Any]) -> Self:
        return cls(attrs["hash_function"], attrs["hash_value"], attrs.get("extra_files_path"), attrs.get("id"))

    def serialize(self, id_encoder: IdEncoder, serialization_options: SerializationOptions) -> dict[str, Any]:
        return serialize_dataset_hash(self, id_encoder, serialization_options)


class OutputDatasetSourceHash:
    """A hash of a source of a job output, in place of :class:`galaxy.model.DatasetSourceHash`."""

    def __init__(self, hash_function: str, hash_value: str, id: int | None = None) -> None:
        self.id = id
        self.hash_function = hash_function
        self.hash_value = hash_value

    def serialize(self, id_encoder: IdEncoder, serialization_options: SerializationOptions) -> dict[str, Any]:
        return serialize_dataset_source_hash(self, id_encoder, serialization_options)


class OutputDatasetSource:
    """A source of the file of a job output, in place of :class:`galaxy.model.DatasetSource`."""

    def __init__(
        self,
        source_uri: str,
        transform: list[dict[str, Any]] | None = None,
        requested_transform: list[dict[str, Any]] | None = None,
        extra_files_path: str | None = None,
        hashes: list[OutputDatasetSourceHash] | None = None,
        id: int | None = None,
    ) -> None:
        self.id = id
        self.source_uri = source_uri
        self.transform = transform
        self.requested_transform = requested_transform
        self.extra_files_path = extra_files_path
        self.hashes = hashes or []

    @classmethod
    def from_attrs(cls, attrs: dict[str, Any]) -> Self:
        hashes = [
            OutputDatasetSourceHash(h["hash_function"], h["hash_value"], h.get("id")) for h in attrs.get("hashes", [])
        ]
        return cls(
            attrs["source_uri"],
            attrs.get("transform"),
            attrs.get("requested_transform"),
            attrs.get("extra_files_path"),
            hashes,
            attrs.get("id"),
        )

    def serialize(self, id_encoder: IdEncoder, serialization_options: SerializationOptions) -> dict[str, Any]:
        return serialize_dataset_source(self, id_encoder, serialization_options)


class OutputDatasetFile(DatasetFiles):
    """The file of a job output, in place of :class:`galaxy.model.Dataset`."""

    states = DatasetState
    # Like galaxy.model.Dataset, all datasets of the process are in one object store.
    object_store: ClassVar["BaseObjectStore | None"] = None

    # The attributes Galaxy imports, DatasetEditAttrs. A new dataset has no id.
    id = ExportedAttribute[int | None](None)
    state = ExportedAttribute[str | None](DatasetState.NEW)
    external_filename = ExportedAttribute[str | None](None)
    file_size = ExportedAttribute[Decimal | None](None)
    object_store_id = ExportedAttribute[str | None](None)
    total_size = ExportedAttribute[Decimal | int | None](None)
    created_from_basename = ExportedAttribute[str | None](None)
    uuid = ExportedAttribute[str | None](None)

    def __init__(self, dataset_attrs: dict[str, Any]) -> None:
        # Galaxy exports more, which it does not import.
        self._attrs = {
            key: value
            for key, value in dataset_attrs.items()
            if key in DatasetEditAttrs.__annotations__ and key not in ("hashes", "sources")
        }
        self.hashes = [OutputDatasetHash.from_attrs(attrs) for attrs in dataset_attrs.get("hashes", [])]
        self.sources = [OutputDatasetSource.from_attrs(attrs) for attrs in dataset_attrs.get("sources", [])]
        self._extra_files_path: str | None = None
        self.external_extra_files_path: str | None = None
        self.deleted = False
        self.purged = False

    def serialize(self, id_encoder: IdEncoder, serialization_options: SerializationOptions) -> dict[str, Any]:
        return serialize_dataset(self, id_encoder, serialization_options)


class OutputDataset(UsesDatasetAndDatatype):
    """A job output, in place of a :class:`galaxy.model.DatasetInstance`."""

    states = DatasetState
    creating_job = None
    history = None
    copied_from_history_dataset_association = None

    # A new dataset has no id.
    id = ExportedAttribute[int | None](None)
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
    hid = ExportedAttribute[int | None](None)
    annotation = ExportedAttribute[str | None]("")
    create_time = ExportedAttribute[str | None](None)
    update_time = ExportedAttribute[str | None](None)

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

    @classmethod
    def new(
        cls, datatypes_registry: "Registry", extension: str, designation: str | None, visible: bool, dbkey: Any
    ) -> Self:
        """Return a new history dataset with a new dataset, as ``HistoryDatasetAssociation`` creates one."""
        return cls(
            {
                "name": "Unnamed dataset",
                "extension": extension,
                "designation": designation,
                "visible": visible,
                "info": None,
                "blurb": None,
                "peek": None,
                # Only set if given, so that the metadata of an input copied to it is kept.
                "metadata": {"dbkey": listify(dbkey)} if dbkey else {},
                "dataset": {"state": DatasetState.NEW, "uuid": str(uuid4())},
            },
            datatypes_registry,
        )

    @property
    def datatypes_registry(self) -> "Registry":
        return self._datatypes_registry

    def make_tag_string_list(self) -> list[str]:
        return list(self._attrs.get("tags") or [])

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

    def serialize(self, id_encoder: IdEncoder, serialization_options: SerializationOptions) -> dict[str, Any]:
        """Return the attributes of the dataset, as ``HistoryDatasetAssociation.serialize`` exports them.

        The attributes Galaxy exported for an output are written back with them.
        """
        metadata = serialize_metadata(self.metadata, UnmappedMetadataFile, id_encoder, serialization_options)
        return {**self._attrs, **serialize_history_dataset(self, metadata, id_encoder, serialization_options)}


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
    # The ids of the job's inputs and outputs, by input and output name.
    input_dataset_mapping = ExportedAttribute[dict[str, list[int]]]()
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

    def serialize(self, include_job_data: bool = True) -> dict[str, Any]:
        """Return the attributes of the job, as ``DirectoryModelExportStore.export_jobs`` exports them.

        With ``include_job_data``, with the job's inputs and outputs.
        """
        if include_job_data:
            return dict(self._attrs)
        return {key: value for key, value in self._attrs.items() if key not in JOB_DATA_KEYS}


# The attributes export_jobs adds to those of a job for its inputs and outputs.
JOB_DATA_KEYS = (
    "input_dataset_mapping",
    "input_dataset_collection_mapping",
    "input_dataset_collection_element_mapping",
    "output_dataset_mapping",
    "output_dataset_collection_mapping",
    "implicit_output_dataset_collection_mapping",
)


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


class _UnusedIdEncoder:
    """Objects exported for editing keep their ids, and new objects get temporary ones, so no id is encoded."""

    def encode_id(self, obj_id: Any, kind: str | None = None) -> str:
        raise NotImplementedError("The metadata process exports objects for editing")


_UNUSED_ID_ENCODER = _UnusedIdEncoder()


class OutputsExportStore:
    """Write the outputs and their job as the model store Galaxy imports after the job."""

    # As set_metadata_portable sets up DirectoryModelExportStore.
    serialization_options = SerializationOptions(
        for_edit=True, serialize_dataset_objects=True, strip_metadata_files=False
    )
    id_encoder: IdEncoder = _UNUSED_ID_ENCODER

    def __init__(self, export_directory: str, job: OutputJob) -> None:
        os.makedirs(export_directory, exist_ok=True)
        self.directory = ModelStoreDirectory(export_directory)
        self.job = job
        self.included_datasets: dict[int, OutputDataset] = {}
        self.job_output_dataset_associations: dict[Any, dict[str, OutputDataset]] = {}

    def add_dataset(self, dataset: OutputDataset) -> None:
        self.included_datasets[id(dataset)] = dataset

    def add_job_output_dataset_associations(self, job_id: Any, name: str, dataset_instance: OutputDataset) -> None:
        self.job_output_dataset_associations.setdefault(job_id, {})[name] = dataset_instance

    def push_metadata_files(self) -> None:
        for dataset in self.included_datasets.values():
            for metadata_element in dataset.metadata.values():
                if isinstance(metadata_element, UnmappedMetadataFile):
                    # The file is already at its object store path.
                    metadata_element.update_from_file(None)

    def finalize(self, discovery_failed: bool = False) -> None:
        """Write the model store, with the job if it created one of the datasets.

        If ``discovery_failed``, write only the job, so that Galaxy fails it, as ``set_metadata_portable`` does.
        """
        id_encoder, serialization_options = self.id_encoder, self.serialization_options
        datasets_attrs = [
            dataset.serialize(id_encoder, serialization_options) for dataset in self.included_datasets.values()
        ]
        jobs_attrs = job_output_associations_attrs(
            self.job_output_dataset_associations,
            lambda dataset: serialization_options.get_identifier(id_encoder, dataset),
        )
        # Like DirectoryModelExportStore, export the job if it created one of the datasets.
        output_ids = {output_id for output_ids in self.job.output_dataset_mapping.values() for output_id in output_ids}
        if any(attrs.get("id") in output_ids for attrs in datasets_attrs):
            jobs_attrs.append(self.job.serialize())
        if discovery_failed:
            # set_metadata_portable then exports the job again, which replaces the jobs written before.
            jobs_attrs = [self.job.serialize(include_job_data=False)]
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
    its galaxy.json, as a data fetch job does, and creates history datasets for the files the
    job wrote for its outputs to discover. :func:`galaxy.metadata.set_metadata.load_job_outputs`
    leaves jobs that need more to the model.
    """

    export_store: "OutputsExportStore"

    def __init__(
        self,
        metadata_params: dict[str, Any],
        tool_provided_metadata: BaseToolProvidedMetadata,
        outputs: dict[str, OutputDataset],
        inputs: dict[str, OutputDataset],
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
        self._inputs = inputs
        self._datatypes_registry = datatypes_registry
        self.export_store = export_store
        self._object_store = object_store
        self._permission_provider = UnusedPermissionProvider()
        self.job_working_directory = working_directory

    @property
    def datatypes_registry(self) -> "Registry":
        return self._datatypes_registry

    @property
    def input_datasets(self) -> dict[str, Any]:
        return dict(self._inputs)

    def get_hda(self, object_id: int) -> OutputDataset | None:
        return self._outputs_by_id.get(object_id)

    def new_dataset_source(self, source_dict: dict[str, Any]) -> OutputDatasetSource:
        return OutputDatasetSource(
            source_dict["source_uri"], source_dict.get("transform"), source_dict.get("requested_transform")
        )

    def new_dataset_hash(self, hash_dict: dict[str, Any]) -> OutputDatasetHash:
        return OutputDatasetHash(hash_dict["hash_function"], hash_dict["hash_value"])

    def new_history_dataset(
        self, extension: str, designation: Any, visible: Any, dbkey: Any, creating_job_id: Any
    ) -> Any:
        return OutputDataset.new(self.datatypes_registry, extension, designation, visible, dbkey)

    def new_library_dataset(self, library_folder: Any, name: Any, extension: str, dbkey: Any) -> Any:
        raise NotImplementedError("Creating datasets needs the model")

    def new_collection_builder(self, collection: Any) -> Any:
        raise NotImplementedError("Populating collections needs the model")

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


def load_input_datasets(
    datasets_attrs: list[dict[str, Any]], job: OutputJob, datatypes_registry: "Registry"
) -> dict[str, OutputDataset]:
    """Return the history datasets that are inputs of the job, by the first input name they are associated with."""
    attrs_by_id = {
        attrs["id"]: attrs
        for attrs in datasets_attrs
        if attrs.get("model_class") == "HistoryDatasetAssociation" and "id" in attrs and "dataset" in attrs
    }
    inputs: dict[str, OutputDataset] = {}
    for input_name, ids in job.input_dataset_mapping.items():
        for input_id in ids:
            if input_id in attrs_by_id:
                inputs.setdefault(input_name, OutputDataset(attrs_by_id[input_id], datatypes_registry))
    return inputs


def _has_metadata_file(value: Any) -> bool:
    if isinstance(value, dict):
        return value.get("model_class") == "MetadataFile" or any(_has_metadata_file(v) for v in value.values())
    if isinstance(value, list):
        return any(_has_metadata_file(v) for v in value)
    return False
