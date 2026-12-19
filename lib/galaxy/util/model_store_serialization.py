"""Serialize the objects of a model store into the attributes Galaxy imports.

The model objects serialize themselves with these functions, and so do the objects that
stand in for them in the metadata process, which writes the outputs of a job and the
datasets it discovers without importing the model
(:mod:`galaxy.metadata.output_datasets`). Both write the same attributes this way.

The functions read the attributes the model classes have, so they take any object that
has them.
"""

from typing import (
    Any,
    Protocol,
)
from uuid import uuid4

from galaxy.util import unicodify


class IdEncoder(Protocol):
    def encode_id(self, obj_id: Any, kind: str | None = None) -> str: ...


class SerializeFilesHandler(Protocol):
    def serialize_files(self, dataset: Any, as_dict: dict[str, Any]) -> None: ...


class SerializationOptions:
    def __init__(
        self,
        for_edit: bool,
        serialize_dataset_objects: bool | None = None,
        serialize_files_handler: SerializeFilesHandler | None = None,
        strip_metadata_files: bool | None = None,
        ignore_errors: bool | None = False,
    ) -> None:
        self.for_edit = for_edit
        if serialize_dataset_objects is None:
            serialize_dataset_objects = for_edit
        self.serialize_dataset_objects = serialize_dataset_objects
        self.serialize_files_handler = serialize_files_handler
        if strip_metadata_files is None:
            # If we're editing datasets - keep MetadataFile(s) in tact. For pure export
            # expect metadata tool to be rerun.
            strip_metadata_files = not for_edit
        self.strip_metadata_files = strip_metadata_files
        # When True, serializers emit best-effort output for histories whose imports left
        # unresolved references (orphan ImplicitCollectionJobsJobAssociation rows, null-id
        # job param refs) instead of raising. Intended for background archival exports.
        self.ignore_errors = ignore_errors

    def attach_identifier(self, id_encoder: IdEncoder, obj: Any, ret_val: dict[str, Any]) -> None:
        if self.for_edit and obj.id:
            ret_val["id"] = obj.id
        elif obj.id:
            ret_val["encoded_id"] = id_encoder.encode_id(obj.id, kind="model_export")
        else:
            if not hasattr(obj, "temp_id"):
                obj.temp_id = uuid4().hex
            ret_val["encoded_id"] = obj.temp_id

    def get_identifier(self, id_encoder: IdEncoder, obj: Any) -> Any:
        if self.for_edit and obj.id:
            return obj.id
        elif obj.id:
            return id_encoder.encode_id(obj.id, kind="model_export")
        else:
            if not hasattr(obj, "temp_id"):
                obj.temp_id = uuid4().hex
            return obj.temp_id

    def get_identifier_for_id(self, id_encoder: IdEncoder, obj_id: Any) -> Any:
        if not obj_id:
            if self.ignore_errors:
                return obj_id
            raise NotImplementedError()
        if self.for_edit:
            return obj_id
        return id_encoder.encode_id(obj_id, kind="model_export")

    def serialize_files(self, dataset: Any, as_dict: dict[str, Any]) -> None:
        if self.serialize_files_handler is not None:
            self.serialize_files_handler.serialize_files(dataset, as_dict)


def _with_identifier(
    attrs: dict[str, Any], obj: Any, id_encoder: IdEncoder, serialization_options: SerializationOptions
) -> dict[str, Any]:
    serialization_options.attach_identifier(id_encoder, obj, attrs)
    return attrs


def serialize_metadata_file(
    metadata_file: Any, id_encoder: IdEncoder, serialization_options: SerializationOptions
) -> dict[str, Any]:
    as_dict = _with_identifier({"model_class": "MetadataFile"}, metadata_file, id_encoder, serialization_options)
    as_dict["uuid"] = str(metadata_file.uuid or "") or None
    return as_dict


def serialize_metadata(
    metadata: Any,
    metadata_file_class: type,
    id_encoder: IdEncoder,
    serialization_options: SerializationOptions,
) -> dict[str, Any]:
    """Serialize the metadata of a dataset instance, whose metadata files are ``metadata_file_class`` objects."""
    processed_metadata = {}
    for name, value in metadata.items():
        # Metadata files are not needed for export because they can be
        # regenerated.
        if isinstance(value, metadata_file_class):
            if serialization_options.strip_metadata_files:
                continue
            else:
                metadata_file: Any = value
                value = metadata_file.serialize(id_encoder, serialization_options)
        processed_metadata[name] = value
    return processed_metadata


def serialize_dataset_hash(
    dataset_hash: Any, id_encoder: IdEncoder, serialization_options: SerializationOptions
) -> dict[str, Any]:
    attrs = {
        "model_class": "DatasetHash",
        "hash_function": dataset_hash.hash_function,
        "hash_value": dataset_hash.hash_value,
        "extra_files_path": dataset_hash.extra_files_path,
    }
    return _with_identifier(attrs, dataset_hash, id_encoder, serialization_options)


def serialize_dataset_source_hash(
    source_hash: Any, id_encoder: IdEncoder, serialization_options: SerializationOptions
) -> dict[str, Any]:
    attrs = {
        "model_class": "DatasetSourceHash",
        "hash_function": source_hash.hash_function,
        "hash_value": source_hash.hash_value,
    }
    return _with_identifier(attrs, source_hash, id_encoder, serialization_options)


def serialize_dataset_source(
    source: Any, id_encoder: IdEncoder, serialization_options: SerializationOptions
) -> dict[str, Any]:
    attrs = {
        "model_class": "DatasetSource",
        "source_uri": source.source_uri,
        "extra_files_path": source.extra_files_path,
        "transform": source.transform,
        "requested_transform": source.requested_transform,
        "hashes": [h.serialize(id_encoder, serialization_options) for h in source.hashes],
    }
    return _with_identifier(attrs, source, id_encoder, serialization_options)


def serialize_dataset(
    dataset: Any, id_encoder: IdEncoder, serialization_options: SerializationOptions
) -> dict[str, Any]:
    # serialize Dataset objects only for jobs that can actually modify these models.
    assert serialization_options.serialize_dataset_objects

    def to_int(n: Any) -> int | None:
        return int(n) if n is not None else None

    attrs = {
        "model_class": "Dataset",
        "state": dataset.state,
        "deleted": dataset.deleted,
        "purged": dataset.purged,
        "external_filename": dataset.external_filename,
        "_extra_files_path": dataset._extra_files_path,
        "file_size": to_int(dataset.file_size),
        "object_store_id": dataset.object_store_id,
        "total_size": to_int(dataset.total_size),
        "created_from_basename": dataset.created_from_basename,
        "uuid": str(dataset.uuid or "") or None,
        "hashes": [h.serialize(id_encoder, serialization_options) for h in dataset.hashes],
        "sources": [s.serialize(id_encoder, serialization_options) for s in dataset.sources],
    }
    return _with_identifier(attrs, dataset, id_encoder, serialization_options)


def serialize_dataset_instance(
    instance: Any,
    model_class: str,
    metadata: dict[str, Any],
    id_encoder: IdEncoder,
    serialization_options: SerializationOptions,
) -> dict[str, Any]:
    """Serialize the attributes that history and library dataset instances share, with their serialized ``metadata``."""
    attrs = {
        "model_class": model_class,
        "create_time": instance.create_time.__str__(),
        "update_time": instance.update_time.__str__(),
        "name": unicodify(instance.name),
        "info": unicodify(instance.info),
        "blurb": instance.blurb,
        "peek": instance.peek,
        "extension": instance.extension,
        "metadata": metadata,
        "designation": instance.designation,
        "deleted": instance.deleted,
        "visible": instance.visible,
        "dataset_uuid": (lambda uuid: str(uuid) if uuid else None)(instance.dataset.uuid),
        "validated_state": instance.validated_state,
        "validated_state_message": instance.validated_state_message,
    }
    return _with_identifier(attrs, instance, id_encoder, serialization_options)


def serialize_dataset_instance_files(
    instance: Any, id_encoder: IdEncoder, serialization_options: SerializationOptions, attrs: dict[str, Any]
) -> None:
    """Add the dataset of ``instance`` to its attributes, or with ``serialize_dataset_objects`` unset its files."""
    if serialization_options.serialize_dataset_objects:
        attrs["dataset"] = instance.dataset.serialize(id_encoder, serialization_options)
    else:
        serialization_options.serialize_files(instance, attrs)
        file_metadata: dict[str, Any] = {}
        dataset = instance.dataset
        hashes = dataset.hashes
        if hashes:
            file_metadata["hashes"] = [h.serialize(id_encoder, serialization_options) for h in hashes]
        if dataset.created_from_basename is not None:
            file_metadata["created_from_basename"] = dataset.created_from_basename
        sources = dataset.sources
        if sources:
            file_metadata["sources"] = [s.serialize(id_encoder, serialization_options) for s in sources]

        attrs["file_metadata"] = file_metadata


def serialize_history_dataset(
    hda: Any, metadata: dict[str, Any], id_encoder: IdEncoder, serialization_options: SerializationOptions
) -> dict[str, Any]:
    """Serialize a history dataset association, with its serialized ``metadata``."""
    attrs = serialize_dataset_instance(hda, "HistoryDatasetAssociation", metadata, id_encoder, serialization_options)
    attrs["state"] = hda.state
    attrs["hid"] = hda.hid
    attrs["annotation"] = unicodify(getattr(hda, "annotation", ""))
    attrs["tags"] = hda.make_tag_string_list()
    attrs["tool_version"] = hda.tool_version
    if hda.history:
        attrs["history_encoded_id"] = serialization_options.get_identifier(id_encoder, hda.history)

    # Handle copied_from_history_dataset_association information...
    copied_from_history_dataset_association_chain = []
    src_hda = hda
    while src_hda.copied_from_history_dataset_association:
        src_hda = src_hda.copied_from_history_dataset_association
        copied_from_history_dataset_association_chain.append(serialization_options.get_identifier(id_encoder, src_hda))
    attrs["copied_from_history_dataset_association_id_chain"] = copied_from_history_dataset_association_chain
    serialize_dataset_instance_files(hda, id_encoder, serialization_options, attrs)
    return attrs


def serialize_library_dataset(
    ldda: Any, metadata: dict[str, Any], id_encoder: IdEncoder, serialization_options: SerializationOptions
) -> dict[str, Any]:
    """Serialize a library dataset dataset association, with its serialized ``metadata``."""
    attrs = serialize_dataset_instance(
        ldda, "LibraryDatasetDatasetAssociation", metadata, id_encoder, serialization_options
    )
    serialize_dataset_instance_files(ldda, id_encoder, serialization_options, attrs)
    return attrs


def serialize_library_folder_dataset(
    library_dataset: Any, id_encoder: IdEncoder, serialization_options: SerializationOptions
) -> dict[str, Any]:
    """Serialize the library dataset of a folder, which links its library dataset dataset association."""
    attrs = {
        "model_class": "LibraryDataset",
        "name": library_dataset.name,
        "info": library_dataset.info,
        "order_id": library_dataset.order_id,
        "ldda": serialize_link(
            library_dataset.library_dataset_dataset_association,
            "LibraryDatasetDatasetAssociation",
            id_encoder,
            serialization_options,
        ),
    }
    return _with_identifier(attrs, library_dataset, id_encoder, serialization_options)


def serialize_library_folder(
    library_folder: Any, id_encoder: IdEncoder, serialization_options: SerializationOptions
) -> dict[str, Any]:
    """Serialize a library folder, with its folders and library datasets."""
    attrs = {
        "model_class": "LibraryFolder",
        "id": library_folder.id,  # FIXME: serialize only in sessionless export mode
        "name": library_folder.name,
        "description": library_folder.description,
        "genome_build": library_folder.genome_build,
        "item_count": library_folder.item_count,
        "order_id": library_folder.order_id,
        "deleted": library_folder.deleted,
        "folders": [folder.serialize(id_encoder, serialization_options) for folder in library_folder.folders],
        "datasets": [dataset.serialize(id_encoder, serialization_options) for dataset in library_folder.datasets],
    }
    return _with_identifier(attrs, library_folder, id_encoder, serialization_options)


def serialize_link(
    obj: Any, model_class: str, id_encoder: IdEncoder, serialization_options: SerializationOptions
) -> dict[str, Any]:
    """Serialize a reference to ``obj``, which is serialized elsewhere."""
    return _with_identifier({"model_class": model_class}, obj, id_encoder, serialization_options)


def serialize_dataset_collection(
    collection: Any, id_encoder: IdEncoder, serialization_options: SerializationOptions
) -> dict[str, Any]:
    attrs = {
        "model_class": "DatasetCollection",
        "type": collection.collection_type,
        "populated_state": collection.populated_state,
        "populated_state_message": collection.populated_state_message,
        "column_definitions": collection.column_definitions,
        "elements": [e.serialize(id_encoder, serialization_options) for e in collection.elements],
    }
    return _with_identifier(attrs, collection, id_encoder, serialization_options)


def serialize_dataset_collection_element(
    element: Any, id_encoder: IdEncoder, serialization_options: SerializationOptions
) -> dict[str, Any]:
    attrs = {
        "model_class": "DatasetCollectionElement",
        "element_type": element.element_type,
        "element_index": element.element_index,
        "element_identifier": element.element_identifier,
        "columns": element.columns,
    }
    _with_identifier(attrs, element, id_encoder, serialization_options)
    if element.element_type == "hda":
        attrs["hda"] = serialize_link(element.hda, "HistoryDatasetAssociation", id_encoder, serialization_options)
    else:
        attrs["child_collection"] = element.element_object.serialize(id_encoder, serialization_options)
    return attrs


def serialize_history_dataset_collection(
    hdca: Any, id_encoder: IdEncoder, serialization_options: SerializationOptions
) -> dict[str, Any]:
    attrs: dict[str, Any] = {
        "model_class": "HistoryDatasetCollectionAssociation",
        "display_name": hdca.display_name(),
        "state": hdca.state,
        "hid": hdca.hid,
        "collection": hdca.collection.serialize(id_encoder, serialization_options),
        "implicit_output_name": hdca.implicit_output_name,
        "tags": hdca.make_tag_string_list(),
    }
    if hdca.history:
        attrs["history_encoded_id"] = serialization_options.get_identifier(id_encoder, hdca.history)

    implicit_input_collections = []
    for implicit_input_collection in hdca.implicit_input_collections:
        input_hdca = implicit_input_collection.input_dataset_collection
        implicit_input_collections.append(
            {
                "name": implicit_input_collection.name,
                "input_dataset_collection": serialization_options.get_identifier(id_encoder, input_hdca),
            }
        )
    if implicit_input_collections:
        attrs["implicit_input_collections"] = implicit_input_collections
    if hdca.implicit_collection_jobs:
        attrs["implicit_collection_jobs"] = serialization_options.get_identifier(
            id_encoder, hdca.implicit_collection_jobs
        )

    # Handle copied_from_history_dataset_association information...
    copied_from_history_dataset_collection_association_chain = []
    src_hdca = hdca
    while src_hdca.copied_from_history_dataset_collection_association:
        src_hdca = src_hdca.copied_from_history_dataset_collection_association
        copied_from_history_dataset_collection_association_chain.append(
            serialization_options.get_identifier(id_encoder, src_hdca)
        )
    attrs["copied_from_history_dataset_collection_association_id_chain"] = (
        copied_from_history_dataset_collection_association_chain
    )
    return _with_identifier(attrs, hdca, id_encoder, serialization_options)
