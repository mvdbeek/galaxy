"""The attribute files of a model store directory.

A model store directory holds one JSON file of attributes per kind of exported object,
next to the dataset files. Reading and writing these files does not need the model, so
code that runs without a Galaxy app, like the metadata process, can use this module
without importing ``galaxy.model``.

The ``...EditAttrs`` types describe the attributes Galaxy reads when a job edits the
objects it was set up with: the job's outputs and the job itself. Galaxy validates them
with pydantic when it imports the model store. They are ``TypedDict`` types, which cost
nothing to define, so code that writes them does not have to import pydantic.
"""

import json
import os
from collections.abc import (
    Callable,
    Mapping,
)
from typing import (
    Any,
    Literal,
    NotRequired,
    Required,
)

from typing_extensions import TypedDict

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


def job_output_associations_attrs(
    job_output_dataset_associations: Mapping[Any, Mapping[str, Any]], exported_key: Callable[[Any], str | int]
) -> list[dict[str, Any]]:
    """Return the attributes that associate the datasets a job created while it ran with the job, by output name.

    ``exported_key`` gives the key a dataset is exported with.
    """
    jobs_attrs = []
    for job_id, associations in job_output_dataset_associations.items():
        output_dataset_mapping: dict[str, list[str | int]] = {}
        for name, dataset in associations.items():
            output_dataset_mapping.setdefault(name, []).append(exported_key(dataset))
        jobs_attrs.append({"id": job_id, "output_dataset_mapping": output_dataset_mapping})
    return jobs_attrs


class DatasetHashEditAttrs(TypedDict):
    """A hash of the dataset of a dataset instance a job edits, as Galaxy attaches it to the dataset."""

    hash_function: str
    hash_value: str
    extra_files_path: str | None


class DatasetSourceHashEditAttrs(TypedDict):
    hash_function: str
    hash_value: str


class DatasetSourceEditAttrs(TypedDict):
    """A source of the dataset of a dataset instance a job edits, as Galaxy attaches it to the dataset."""

    source_uri: str
    transform: list[dict[str, Any]] | None
    # Galaxy treats the transform of a source without it as the requested transform of a deferred dataset.
    requested_transform: NotRequired[list[dict[str, Any]] | None]
    extra_files_path: str | None
    hashes: list[DatasetSourceHashEditAttrs]


class DatasetEditAttrs(TypedDict, total=False):
    """The attributes of the dataset of a dataset instance a job edits."""

    id: int
    # Galaxy sets these as DatasetAttributeImportModel reads them.
    state: str | None
    external_filename: str | None
    file_size: int | None
    object_store_id: str | None
    total_size: int | None
    created_from_basename: str | None
    uuid: str | None
    # Galaxy attaches these to the dataset.
    hashes: list[DatasetHashEditAttrs]
    sources: list[DatasetSourceEditAttrs]


class DatasetInstanceEditAttrs(TypedDict, total=False):
    """The attributes of a dataset instance a job edits."""

    model_class: Required[Literal["HistoryDatasetAssociation", "LibraryDatasetDatasetAssociation"]]
    id: Required[int]
    name: str | None
    extension: str | None
    info: str | None
    blurb: str | None
    peek: str | None
    designation: str | None
    # MetadataFile values are references to metadata files, which Galaxy replaces with the files.
    metadata: dict[str, Any]
    tool_version: str | None
    validated_state: str
    validated_state_message: str | None
    # Galaxy only applies a request to show the output, and only if the job failed.
    visible: bool | None
    dataset: DatasetEditAttrs


# The attributes of a dataset instance that Galaxy sets as the job reports them.
DATASET_INSTANCE_EDIT_ATTRIBUTES = (
    "name",
    "extension",
    "info",
    "blurb",
    "peek",
    "designation",
    "metadata",
    "tool_version",
    "validated_state",
    "validated_state_message",
)


class DatasetCollectionEditAttrs(TypedDict, total=False):
    """The attributes of a dataset collection a job edits, e.g. one whose elements it discovered."""

    id: Required[int]
    collection_type: str
    populated_state: str
    populated_state_message: str | None
    column_definitions: list[dict[str, Any]] | None
    element_count: int | None
    elements: list[dict[str, Any]]


DATASET_COLLECTION_EDIT_ATTRIBUTES = (
    "collection_type",
    "populated_state",
    "populated_state_message",
    "column_definitions",
    "element_count",
)

# The keys of input and output objects, by input or output name.
JobIOMapping = dict[str, list[int | str] | None]


class JobEditAttrs(TypedDict, total=False):
    """The attributes of the job that wrote the model store."""

    id: Required[int]
    state: str | None
    command_line: str | None
    info: str | None
    exit_code: int | None
    traceback: str | None
    job_messages: list[dict[str, Any]] | None
    tool_stdout: str | None
    tool_stderr: str | None
    job_stdout: str | None
    job_stderr: str | None
    # The tool streams of model stores written before Galaxy 20.09.
    stdout: str | None
    stderr: str | None
    galaxy_version: str | None
    tool_state: dict[str, Any] | None
    object_store_id: str | None
    object_store_id_overrides: dict[str, str | None] | None
    input_dataset_mapping: JobIOMapping
    input_dataset_collection_mapping: JobIOMapping
    input_dataset_collection_element_mapping: JobIOMapping
    output_dataset_mapping: JobIOMapping
    output_dataset_collection_mapping: JobIOMapping
    implicit_output_dataset_collection_mapping: JobIOMapping


# The attributes of the job that Galaxy sets as the job reports them, unless they are null.
JOB_EDIT_ATTRIBUTES = (
    "info",
    "exit_code",
    "traceback",
    "job_messages",
    "tool_stdout",
    "tool_stderr",
    "job_stdout",
    "job_stderr",
    "galaxy_version",
    "tool_state",
    "object_store_id",
    "object_store_id_overrides",
)
