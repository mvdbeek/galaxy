"""Set the metadata of a job with and without the model, and report where the results differ.

Setting metadata without the model, :func:`~galaxy.metadata.set_metadata.set_metadata_without_model`,
writes what the model path writes, from objects that stand in for the model. Tests run the metadata
process of their jobs in this mode, with ``GALAXY_SET_METADATA_COMPARE_PATHS=1`` in the job
environment, to check that both paths give Galaxy the same results.

The results are compared as Galaxy reads them. The model stores of extended metadata are read
through the ``...EditAttrs`` types the model store import validates them with, so attributes
Galaxy does not import are left out. Metadata files are compared by their content, and so are
the files and extra files of the datasets, which datatypes may rewrite when they set metadata.
The datasets and other objects the job created get new uuids and temporary ids on each path,
which are compared by the order they first appear in.

The job directory and the files of the outputs, which datatypes may rewrite when they set
metadata and which extended metadata stores in the object store, are copied before setting
metadata without the model, and restored afterwards.
The model path then sets the metadata of the job as without this mode, and the comparison is
written to :data:`COMPARISON_FILENAME` in the job's metadata directory.

The rest of the object store is not restored. Metadata files that the path without the model
wrote there are left behind, with their own uuids.
"""

import hashlib
import json
import logging
import os
import shutil
import tempfile
import traceback
from collections.abc import Callable
from pathlib import Path
from typing import Any

from pydantic import TypeAdapter

from galaxy.datatypes.metadata import MetadataTempFile
from galaxy.job_execution.compute_environment import dataset_path_to_extra_path
from galaxy.metadata.output_datasets import OutputDatasetFile
from galaxy.metadata.set_metadata import (
    build_object_store,
    get_metadata_params,
    set_metadata_without_model,
)
from galaxy.model.store import (
    dataset_collection_edit_attrs,
    dataset_instance_edit_attrs,
    job_edit_attrs,
)
from galaxy.objectstore.dataset_files import (
    DatasetFiles,
    MetadataFileLocation,
)
from galaxy.util.model_store_directory import (
    ATTRS_FILENAME_COLLECTIONS,
    ATTRS_FILENAME_CONVERSIONS,
    ATTRS_FILENAME_DATASETS,
    ATTRS_FILENAME_DATASETS_PROVENANCE,
    ATTRS_FILENAME_EXPORT,
    ATTRS_FILENAME_IMPLICIT_COLLECTION_JOBS,
    ATTRS_FILENAME_INVOCATIONS,
    ATTRS_FILENAME_JOBS,
    ATTRS_FILENAME_LIBRARIES,
    ATTRS_FILENAME_LIBRARY_FOLDERS,
    ModelStoreDirectory,
)

log = logging.getLogger(__name__)

COMPARISON_FILENAME = "metadata_paths_comparison.json"

# The attribute files of the model store that extended metadata writes for Galaxy to import.
ATTRS_FILENAMES = (
    ATTRS_FILENAME_DATASETS,
    ATTRS_FILENAME_DATASETS_PROVENANCE,
    ATTRS_FILENAME_LIBRARIES,
    ATTRS_FILENAME_LIBRARY_FOLDERS,
    ATTRS_FILENAME_COLLECTIONS,
    ATTRS_FILENAME_CONVERSIONS,
    ATTRS_FILENAME_JOBS,
    ATTRS_FILENAME_IMPLICIT_COLLECTION_JOBS,
    ATTRS_FILENAME_INVOCATIONS,
    ATTRS_FILENAME_EXPORT,
)
# Edited objects are read as the model store import reads them.
EDIT_ATTRS_ADAPTERS: dict[str, TypeAdapter[Any]] = {
    ATTRS_FILENAME_DATASETS: dataset_instance_edit_attrs,
    ATTRS_FILENAME_JOBS: job_edit_attrs,
    ATTRS_FILENAME_COLLECTIONS: dataset_collection_edit_attrs,
}

Results = dict[str, Any]


def set_metadata_comparing_paths(set_metadata_with_model: Callable[[], None]) -> None:
    """Set the metadata of the job in the working directory with the model, after comparing both paths."""
    job_directory = Path(os.path.abspath(os.getcwd()))
    output_paths = _output_paths(job_directory)
    snapshot = Path(tempfile.mkdtemp(prefix="job_directory_before_metadata_"))
    results_without_model: Results | None = None
    differences: list[dict[str, Any]] | None = None
    try:
        (snapshot / "job").mkdir()
        _copy_contents(job_directory, snapshot / "job")
        _copy_paths(output_paths, snapshot / "outputs")
        try:
            if set_metadata_without_model():
                results_without_model = read_results(job_directory)
        except Exception:
            differences = [_error("without_model")]
        _clear(job_directory)
        _copy_contents(snapshot / "job", job_directory)
        _restore_paths(output_paths, snapshot / "outputs")
    finally:
        shutil.rmtree(snapshot, ignore_errors=True)
    set_metadata_with_model()
    if results_without_model is not None:
        try:
            differences = compare_results(read_results(job_directory), results_without_model)
        except Exception:
            differences = [_error("with_model")]
    if differences is None:
        # The job needs the model, there is nothing to compare.
        return
    for difference in differences:
        log.error("Setting metadata with and without the model differs: %s", json.dumps(difference, sort_keys=True))
    with open(job_directory / "metadata" / COMPARISON_FILENAME, "w") as f:
        json.dump({"differences": differences}, f, sort_keys=True, indent=1)


def _error(path: str) -> dict[str, Any]:
    """Report the exception raised setting metadata, or reading what it wrote, on one path."""
    return {"name": "error", path: traceback.format_exc()}


def read_results(job_directory: Path) -> Results:
    """Return what setting metadata wrote for Galaxy in ``job_directory``, as Galaxy reads it."""
    metadata_directory = job_directory / "metadata"
    metadata_params = get_metadata_params(job_directory)
    results: Results = {}
    for output_name in metadata_params["outputs"]:
        for prefix in ("metadata_results_", "metadata_out_"):
            path = metadata_directory / f"{prefix}{output_name}"
            if path.exists():
                results[path.name] = _read_metadata_file(path)
    job_metadata = job_directory / metadata_params["job_metadata"]
    if job_metadata.exists():
        results["job_metadata"] = job_metadata.read_text()
    if not (metadata_directory / "object_store_conf.json").exists():
        # Datatypes may rewrite the files of the outputs when they set metadata.
        for output_name, output in metadata_params["outputs"].items():
            if output_path := output.get("filename_override"):
                results[f"output_files/{output_name}"] = {
                    "content": _content(output_path),
                    "extra_files": _directory_contents(dataset_path_to_extra_path(output_path)),
                }
    populated = metadata_directory / "outputs_populated"
    if populated.is_dir():
        model_store = ModelStoreDirectory(populated)
        # Locates the metadata files of the outputs, as load_output_datasets sets it up.
        OutputDatasetFile.object_store = build_object_store(job_directory)
        for filename in ATTRS_FILENAMES:
            if model_store.has(filename):
                attrs = model_store.read(filename)
                if filename in EDIT_ATTRS_ADAPTERS:
                    attrs = [_edited_attrs(filename, object_attrs) for object_attrs in attrs]
                results[f"outputs_populated/{filename}"] = attrs
    return results


def compare_results(with_model: Results, without_model: Results) -> list[dict[str, Any]]:
    """Return the values that setting metadata with and without the model wrote differently, by where they are."""
    differences: list[dict[str, Any]] = []
    _compare(_with_numbered_new_ids(with_model), _with_numbered_new_ids(without_model), "", differences)
    return differences


# The keys of the identifiers that are new on each path: the temporary ids of new objects, and the
# uuids of new datasets.
NEW_ID_KEYS = ("encoded_id", "uuid", "dataset_uuid")


def _with_numbered_new_ids(results: Results) -> Results:
    """Return ``results`` with the identifiers new objects got replaced by the order they first appear in."""
    numbers: dict[str, str] = {}

    def collect(value: Any, new_object: bool) -> None:
        if isinstance(value, dict):
            # Library folders are serialized with their id, which is None for new ones.
            new_object = new_object or value.get("id") is None
            for key in sorted(value):
                item = value[key]
                if new_object and key in NEW_ID_KEYS and isinstance(item, str):
                    numbers.setdefault(item, f"new-{len(numbers) + 1}")
                collect(item, new_object)
        elif isinstance(value, list):
            for item in value:
                collect(item, new_object)

    def replace(value: Any) -> Any:
        if isinstance(value, dict):
            return {key: replace(item) for key, item in value.items()}
        if isinstance(value, list):
            return [replace(item) for item in value]
        if isinstance(value, str):
            return numbers.get(value, value)
        return value

    for name in sorted(results):
        if name.startswith("outputs_populated/"):
            collect(results[name], False)
    with_numbered_ids: Results = replace(results)
    return with_numbered_ids


def _compare(with_model: Any, without_model: Any, name: str, differences: list[dict[str, Any]]) -> None:
    if isinstance(with_model, dict) and isinstance(without_model, dict):
        for key in sorted(set(with_model) | set(without_model)):
            _compare(with_model.get(key), without_model.get(key), f"{name}/{key}" if name else key, differences)
    elif isinstance(with_model, list) and isinstance(without_model, list) and len(with_model) == len(without_model):
        for index, (item_with_model, item_without_model) in enumerate(zip(with_model, without_model)):
            _compare(item_with_model, item_without_model, f"{name}[{index}]", differences)
    elif with_model != without_model:
        differences.append({"name": name, "with_model": with_model, "without_model": without_model})


def _read_metadata_file(path: Path) -> Any:
    value = json.loads(path.read_text() or "null")
    if path.name.startswith("metadata_results_") and isinstance(value, list) and not value[0] and value[1]:
        # The tracebacks of the paths differ, the error they end with does not.
        value = [False, value[1].strip().splitlines()[-1]]
    if isinstance(value, dict):
        value = {name: _metadata_temp_file_content(metadata_value) for name, metadata_value in value.items()}
    return value


def _metadata_temp_file_content(value: Any) -> Any:
    if MetadataTempFile.is_JSONified_value(value):
        # Each path writes the file under a new temporary name.
        return {"__class__": value["__class__"], "content": _content(value["filename"]), "kwds": value.get("kwds")}
    return value


def _edited_attrs(filename: str, object_attrs: dict[str, Any]) -> Any:
    if filename == ATTRS_FILENAME_COLLECTIONS:
        return _edited_collection_attrs(object_attrs)
    if "id" not in object_attrs:
        if filename == ATTRS_FILENAME_DATASETS and "dataset" in object_attrs:
            return _new_dataset_attrs(object_attrs)
        return object_attrs
    edited = EDIT_ATTRS_ADAPTERS[filename].validate_python(object_attrs)
    if filename == ATTRS_FILENAME_DATASETS and "dataset" in edited:
        dataset = OutputDatasetFile(edited["dataset"])
        if "metadata" in edited:
            edited["metadata"] = _with_metadata_file_contents(edited["metadata"], dataset)
        edited["dataset"] = {**edited["dataset"], **_file_contents(dataset)}
    return edited


def _edited_collection_attrs(object_attrs: dict[str, Any]) -> Any:
    """Return what Galaxy imports of a history collection or a collection, with the elements of the collection."""
    if "collection" in object_attrs:
        collection_attrs = _edited_collection_attrs(object_attrs["collection"])
        if "id" in object_attrs:
            # Galaxy edits the collection of a history collection it has, and not the history collection.
            return {"id": object_attrs["id"], "collection": collection_attrs}
        return {**object_attrs, "collection": collection_attrs}
    if "id" in object_attrs:
        return EDIT_ATTRS_ADAPTERS[ATTRS_FILENAME_COLLECTIONS].validate_python(object_attrs)
    return object_attrs


def _new_dataset_attrs(object_attrs: dict[str, Any]) -> dict[str, Any]:
    """Return the attributes of a dataset the job created, with the content of its files and metadata files."""
    dataset = OutputDatasetFile(object_attrs["dataset"])
    return {
        **object_attrs,
        "metadata": _with_metadata_file_contents(object_attrs.get("metadata"), dataset),
        "dataset": {**object_attrs["dataset"], **_file_contents(dataset)},
    }


def _file_contents(dataset: DatasetFiles) -> dict[str, Any]:
    """Return the content of the file of ``dataset`` in the object store, and of its extra files."""
    object_store = dataset.object_store
    assert object_store is not None
    content = _content(object_store.get_filename(dataset, sync_cache=False)) if object_store.exists(dataset) else None
    return {"content": content, "extra_files": _directory_contents(dataset.get_extra_files_path(sync_cache=False))}


def _directory_contents(directory: str) -> dict[str, str | None]:
    """Return the content of the files in ``directory``, by their path in it."""
    contents: dict[str, str | None] = {}
    for root, _, filenames in os.walk(directory):
        for filename in filenames:
            path = os.path.join(root, filename)
            contents[os.path.relpath(path, directory)] = _content(path)
    return contents


def _with_metadata_file_contents(value: Any, dataset: DatasetFiles) -> Any:
    if isinstance(value, dict):
        if value.get("model_class") == "MetadataFile":
            # Each path creates metadata files with a new uuid.
            metadata_file = _MetadataFile(value["uuid"], dataset)
            object_store = dataset.object_store
            assert object_store is not None
            path = object_store.get_filename(
                metadata_file, sync_cache=False, **metadata_file.object_store_path_kwargs()
            )
            return {"model_class": "MetadataFile", "content": _content(path)}
        return {key: _with_metadata_file_contents(item, dataset) for key, item in value.items()}
    if isinstance(value, list):
        return [_with_metadata_file_contents(item, dataset) for item in value]
    return value


def _content(path: str | os.PathLike[str]) -> str | None:
    try:
        with open(path, "rb") as f:
            return hashlib.sha256(f.read()).hexdigest()
    except FileNotFoundError:
        return None


class _MetadataFile(MetadataFileLocation):
    def __init__(self, uuid: str, dataset: DatasetFiles) -> None:
        self.id = None
        self.uuid = uuid
        self.object_store_id = None
        self._dataset = dataset

    @property
    def dataset(self) -> DatasetFiles:
        return self._dataset


def _output_paths(job_directory: Path) -> list[Path]:
    """Return the paths of the files and extra files of the outputs outside ``job_directory``, as they may be."""
    metadata_params = get_metadata_params(job_directory)
    output_paths: list[str] = []
    for output in metadata_params["outputs"].values():
        for output_path in (output.get("filename_override"), output.get("filename_fallback")):
            if output_path:
                output_paths.extend((output_path, dataset_path_to_extra_path(output_path)))
    if (job_directory / "metadata" / "object_store_conf.json").exists():
        # Extended metadata stores the outputs in the object store.
        OutputDatasetFile.object_store = object_store = build_object_store(job_directory)
        datasets_attrs = ModelStoreDirectory(job_directory / "metadata" / "outputs_new").read(ATTRS_FILENAME_DATASETS)
        output_keys = {(output.get("model_class"), output["id"]) for output in metadata_params["outputs"].values()}
        for dataset_attrs in datasets_attrs:
            if (dataset_attrs.get("model_class"), dataset_attrs.get("id")) in output_keys:
                dataset = OutputDatasetFile(dataset_attrs["dataset"])
                output_paths.extend((object_store.construct_path(dataset, in_cache=True), dataset.extra_files_path))
    paths: list[Path] = []
    for output_path in output_paths:
        path = Path(output_path)
        if not path.is_relative_to(job_directory) and path not in paths:
            paths.append(path)
    return paths


def _copy_paths(paths: list[Path], destination: Path) -> None:
    destination.mkdir()
    for index, path in enumerate(paths):
        if path.is_dir():
            shutil.copytree(path, destination / str(index), symlinks=True)
        elif path.exists():
            shutil.copy2(path, destination / str(index), follow_symlinks=False)


def _restore_paths(paths: list[Path], source: Path) -> None:
    """Restore ``paths`` from their copies in ``source``, and remove those that did not exist."""
    for index, path in enumerate(paths):
        if path.is_dir() and not path.is_symlink():
            shutil.rmtree(path)
        elif path.exists() or path.is_symlink():
            path.unlink()
        copy = source / str(index)
        if copy.is_dir() and not copy.is_symlink():
            shutil.copytree(copy, path, symlinks=True)
        elif copy.exists() or copy.is_symlink():
            shutil.copy2(copy, path, follow_symlinks=False)


def _copy_contents(source: Path, destination: Path) -> None:
    for path in source.iterdir():
        if path.is_dir() and not path.is_symlink():
            shutil.copytree(path, destination / path.name, symlinks=True)
        else:
            shutil.copy2(path, destination / path.name, follow_symlinks=False)


def _clear(directory: Path) -> None:
    # The working directory of the process is the job directory, so keep the directory itself.
    for path in directory.iterdir():
        if path.is_dir() and not path.is_symlink():
            shutil.rmtree(path)
        else:
            path.unlink()
