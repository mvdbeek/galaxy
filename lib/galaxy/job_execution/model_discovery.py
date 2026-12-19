"""Discover files to add to a model store as model objects.

The discovery itself, which does not need the model, is in :mod:`galaxy.tool_util.output_discovery`
and :mod:`galaxy.job_execution.dataset_discovery`. The high-level utilities in this file persist Galaxy
model objects corresponding to files in contexts other than job output discovery, e.g. building
model stores from data fetch requests.
"""

import logging
from typing import (
    Any,
    Optional,
    TYPE_CHECKING,
)

import galaxy.model
from galaxy.job_execution.dataset_discovery import (
    discovered_file_for_element,
    get_required_item,
    MetadataSourceProvider,
    ModelPersistenceContext,
    persist_elements_to_folder,
    persist_hdas,
    UnusedMetadataSourceProvider,
    UnusedPermissionProvider,
)
from galaxy.model import (
    _get_datatypes_registry,
    LibraryFolder,
)
from galaxy.model.dataset_collections.builder import BoundCollectionBuilder
from galaxy.model.tags import GalaxySessionlessTagHandler
from galaxy.objectstore import ObjectStore
from galaxy.tool_util.output_discovery import DiscoveredResult
from galaxy.util.hash_util import HASH_NAME_MAP

if TYPE_CHECKING:
    from galaxy.datatypes.registry import Registry
    from galaxy.model.dataset_collections.structure import UninitializedTree
    from galaxy.model.store import (
        DirectoryModelExportStore,
        ModelExportStore,
    )

log = logging.getLogger(__name__)


class ModelBackedPersistenceContext(ModelPersistenceContext):
    """A :class:`ModelPersistenceContext` that creates model objects for what it discovers."""

    @property
    def datatypes_registry(self) -> "Registry":
        return _get_datatypes_registry()

    def new_history_dataset(
        self, extension: str, designation, visible, dbkey, creating_job_id
    ) -> galaxy.model.HistoryDatasetAssociation:
        return galaxy.model.HistoryDatasetAssociation(
            extension=extension,
            designation=designation,
            visible=visible,
            dbkey=dbkey,
            create_dataset=True,
            flush=False,
            sa_session=self.sa_session,
            creating_job_id=creating_job_id,
        )

    def new_library_dataset(
        self, library_folder: LibraryFolder, name, extension: str, dbkey
    ) -> galaxy.model.LibraryDatasetDatasetAssociation:
        ld = galaxy.model.LibraryDataset(folder=library_folder, name=name)
        ldda = galaxy.model.LibraryDatasetDatasetAssociation(
            name=name,
            extension=extension,
            dbkey=dbkey,
            user=self.user,
            create_dataset=True,
            flush=False,
            sa_session=self.sa_session,
        )
        ld.library_dataset_dataset_association = ldda
        self.add_library_dataset_to_folder(library_folder, ld)
        return ldda

    def new_dataset_source(self, source_dict: dict[str, Any]) -> galaxy.model.DatasetSource:
        source = galaxy.model.DatasetSource()
        source.source_uri = source_dict["source_uri"]
        source.transform = source_dict.get("transform")
        source.requested_transform = source_dict.get("requested_transform")
        return source

    def new_dataset_hash(self, hash_dict: dict[str, Any]) -> galaxy.model.DatasetHash:
        hash_object = galaxy.model.DatasetHash()
        hash_object.hash_function = hash_dict["hash_function"]
        hash_object.hash_value = hash_dict["hash_value"]
        return hash_object

    def new_collection_builder(self, collection: galaxy.model.DatasetCollection) -> BoundCollectionBuilder:
        return BoundCollectionBuilder(collection)

    def get_hda(self, object_id) -> galaxy.model.HistoryDatasetAssociation | None:
        sa_session = self.sa_session
        assert sa_session
        return sa_session.get(galaxy.model.HistoryDatasetAssociation, object_id)


class SessionlessModelPersistenceContext(ModelBackedPersistenceContext):
    """A variant of ModelPersistenceContext that persists to an export store instead of database directly."""

    def __init__(
        self,
        object_store: ObjectStore | None,
        export_store: Optional["ModelExportStore"],
        working_directory: str,
        allows_external_output_paths: bool = False,
    ) -> None:
        self._permission_provider = UnusedPermissionProvider()
        self._metadata_source_provider = UnusedMetadataSourceProvider()
        self._object_store = object_store
        self.export_store = export_store
        self._flush_per_n_datasets = None
        self.discovered_file_count = 0
        self.max_discovered_files = float("inf")
        self.job_working_directory = working_directory  # TODO: rename...
        self.allows_external_output_paths = allows_external_output_paths

    @property
    def tag_handler(self):
        return GalaxySessionlessTagHandler(self.sa_session, galaxy_session=None)

    @property
    def sa_session(self):
        return None

    @property
    def user(self):
        return None

    @property
    def job(self):
        return None

    @property
    def permission_provider(self) -> UnusedPermissionProvider:
        return self._permission_provider

    @property
    def metadata_source_provider(self) -> MetadataSourceProvider:
        return self._metadata_source_provider

    @property
    def object_store(self) -> ObjectStore | None:
        return self._object_store

    @property
    def flush_per_n_datasets(self) -> int | None:
        return self._flush_per_n_datasets

    def add_tags_to_datasets(self, datasets, tag_lists):
        user = galaxy.model.User()
        if any(tag_lists):
            for dataset, tags in zip(datasets, tag_lists):
                self.tag_handler.add_tags_from_list(user, dataset, tags, flush=False)

    def add_library_dataset_to_folder(self, library_folder, ld):
        library_folder.datasets.append(ld)
        ld.order_id = library_folder.item_count
        library_folder.item_count += 1

    def get_library_folder(self, destination):
        folder = LibraryFolder()
        folder.id = destination.get("library_folder_id")
        return folder

    def get_hdca(self, object_id):
        raise NotImplementedError()

    def create_hdca(self, name: str, structure: "UninitializedTree"):
        collection = galaxy.model.DatasetCollection(
            collection_type=structure.collection_type_description.collection_type, populated=False
        )
        return galaxy.model.HistoryDatasetCollectionAssociation(name=name, collection=collection)

    def create_library_folder(self, parent_folder: LibraryFolder, name: str, description: str):
        nested_folder = LibraryFolder(name=name, description=description, order_id=parent_folder.item_count)
        parent_folder.item_count += 1
        parent_folder.folders.append(nested_folder)
        return nested_folder

    def persist_library_folder(self, library_folder: LibraryFolder) -> None:
        assert self.export_store
        self.export_store.export_library_folder(library_folder)

    def add_datasets_to_history(self, datasets, for_output_dataset=None):
        # Consider copying these datasets to for_output_dataset copied histories
        # somehow. Not sure it is worth the effort/complexity?
        assert self.export_store
        for dataset in datasets:
            self.export_store.add_dataset(dataset)

    def persist_object(self, obj):
        """No-op right now for the sessionless variant of this.

        This works currently because either things are added to a target history with add_datasets_to_history
        or the parent LibraryFolder was added to the export store in persist_target_to_export_store.
        """

    def flush(self):
        """No-op for the sessionless variant of this, no database to flush."""

    def add_output_dataset_association(self, name, dataset):
        """No-op, no job context to persist this association for."""

    def get_implicit_collection_jobs_association_id(self):
        """No-op, no job context."""


def persist_target_to_export_store(
    target_dict: dict[str, Any],
    export_store: "DirectoryModelExportStore",
    object_store: ObjectStore,
    work_directory: str,
):
    replace_request_syntax_sugar(target_dict)
    model_persistence_context = SessionlessModelPersistenceContext(
        object_store, export_store, work_directory, allows_external_output_paths=True
    )

    assert "destination" in target_dict
    assert "elements" in target_dict
    destination = target_dict["destination"]
    elements = target_dict["elements"]

    assert "type" in destination
    destination_type = destination["type"]

    assert destination_type in ["library", "hdas", "hdca"]
    if destination_type == "library":
        name = get_required_item(destination, "name", "Must specify a library name")
        description = destination.get("description", "")
        synopsis = destination.get("synopsis", "")
        root_folder = LibraryFolder(name=name, description="")
        library = galaxy.model.Library(
            name=name,
            description=description,
            synopsis=synopsis,
            root_folder=root_folder,
        )
        persist_elements_to_folder(model_persistence_context, elements, root_folder)
        export_store.export_library(library)
    elif destination_type == "hdas":
        persist_hdas(elements, model_persistence_context)
    elif destination_type == "hdca":
        name = get_required_item(target_dict, "name", "Must specify a HDCA name")
        collection_type = get_required_item(target_dict, "collection_type", "Must specify an HDCA collection_type")
        collection = galaxy.model.DatasetCollection(
            collection_type=collection_type,
        )
        hdca = galaxy.model.HistoryDatasetCollectionAssociation(
            name=name,
            collection=collection,
        )
        persist_elements_to_hdca(model_persistence_context, elements, hdca)
        export_store.add_dataset_collection(hdca)


def persist_elements_to_hdca(
    model_persistence_context: ModelPersistenceContext,
    elements,
    hdca,
    collector=None,
):
    discovered_files: list[DiscoveredResult] = []

    collection = hdca.collection
    root_collection_builder = model_persistence_context.new_collection_builder(collection)

    def add_to_discovered_files(elements, parent_identifiers=None, collection_builder=None):
        if collection_builder is None:
            collection_builder = root_collection_builder

        parent_identifiers = parent_identifiers or []
        for element in elements:
            if "elements" in element:
                element_collection_builder = collection_builder.get_level(
                    element["name"],
                    row=element.get("row"),
                )
                add_to_discovered_files(
                    element["elements"],
                    parent_identifiers + [element["name"]],
                    collection_builder=element_collection_builder,
                )
            else:
                discovered_file = discovered_file_for_element(
                    element, model_persistence_context, parent_identifiers, collector=collector
                )
                discovered_files.append(discovered_file)

    add_to_discovered_files(elements)

    model_persistence_context.populate_collection_elements(
        collection,
        root_collection_builder,
        discovered_files,
    )
    root_collection_builder.populate()


def validate_and_normalize_target(obj):
    replace_request_syntax_sugar(obj)


def replace_request_syntax_sugar(obj):
    # For data libraries and hdas to make sense - allow items and items_from in place of elements
    # and elements_from. This is destructive and modifies the supplied request.
    if isinstance(obj, list):
        for el in obj:
            replace_request_syntax_sugar(el)
    elif isinstance(obj, dict):
        if "items" in obj:
            obj["elements"] = obj["items"]
            del obj["items"]
        if "items_from" in obj:
            obj["elements_from"] = obj["items_from"]
            del obj["items_from"]
        for value in obj.values():
            replace_request_syntax_sugar(value)

        if "src" in obj or "filename" in obj:
            # item...
            new_hashes = []
            for key in HASH_NAME_MAP.keys():
                if key in obj and obj[key] is not None:
                    new_hashes.append({"hash_function": key, "hash_value": obj[key]})
                    del obj[key]
                if key.lower() in obj and obj[key.lower()] is not None:
                    new_hashes.append({"hash_function": key, "hash_value": obj[key.lower()]})
                    del obj[key.lower()]
            # hack around pydantic stick a None in here for data fetch models.
            if "hashes" in obj and obj["hashes"] is None:
                obj["hashes"] = []
            obj.setdefault("hashes", []).extend(new_hashes)
