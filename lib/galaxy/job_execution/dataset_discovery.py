"""Discover the files a job or a data fetch request created, and the datasets to create for them.

Works with the "JSON" format of the Fetch API, galaxy.json imports, etc.
:mod:`galaxy.tool_util.output_discovery` finds the files. :class:`ModelPersistenceContext`
creates datasets for them through hooks its subclasses implement, so that this module does
not need the model: :mod:`galaxy.job_execution.model_discovery` creates model objects.
"""

import abc
import logging
import os
from collections.abc import (
    Callable,
    Iterable,
)
from decimal import Decimal
from typing import (
    Any,
    Optional,
    TYPE_CHECKING,
    Union,
)

from galaxy.datatypes import sniff
from galaxy.datatypes.data import Directory
from galaxy.exceptions import RequestParameterInvalidException
from galaxy.objectstore import (
    ObjectStore,
    persist_extra_files,
)
from galaxy.schema.states import (
    DatasetState,
    JobState,
)
from galaxy.tool_util.dataset_collections.builder import (
    BoundCollectionBuilder,
    CollectionBuilder,
)
from galaxy.tool_util.output_discovery import (
    discover_target_directory,
    DiscoveredDeferredFile,
    DiscoveredFile,
    DiscoveredFileError,
    DiscoveredResult,
    JsonCollectedDatasetMatch,
)
from galaxy.util import (
    chunk_iterable,
    ExecutionTimer,
)
from galaxy.util.job_output_paths import (
    ensure_path_in_directory,
    ExternalOutputPathNotAllowedError,
    JobOutputNameTooLongError,
    safe_path_from_directory,
)

if TYPE_CHECKING:
    from sqlalchemy.orm.scoping import scoped_session

    from galaxy.datatypes.registry import Registry
    from galaxy.model import (
        DatasetInstance,
        Job,
        LibraryFolder,
    )
    from galaxy.model.store import SessionlessContext

log = logging.getLogger(__name__)

UNSET = object()


class MaxDiscoveredFilesExceededError(ValueError):
    pass


def resolve_discovered_extension(ext: str, path: str | None, datatypes_registry: "Registry") -> str:
    """Resolve the ``_sniff_`` and ``_infer_from_file_name_`` extensions of a discovered file."""
    if path is None:
        return ext
    if ext == "_sniff_":
        # Discovered files are stored as is, so compressed files must get a compressed datatype.
        return sniff.guess_ext(path, datatypes_registry.sniff_order, auto_decompress=False)
    if ext == "_infer_from_file_name_":
        return datatypes_registry.get_datatype_from_filename(os.path.basename(path)).file_ext
    return ext


class ModelPersistenceContext(metaclass=abc.ABCMeta):
    """Class for creating datasets while finding files.

    This class implement the create_dataset method that takes care of populating metadata
    required for datasets and other potential model objects.
    """

    job_working_directory: str  # TODO: rename
    max_discovered_files = float("inf")
    discovered_file_count: int

    allows_external_output_paths: bool = False
    # Directory a JSON MetadataTempFile in dataset attributes may be read from; None rejects them.
    metadata_tmp_files_dir: str | None = None

    def get_job(self) -> "Job | None":
        return getattr(self, "job", None)

    def create_dataset(
        self,
        ext,
        designation,
        visible,
        dbkey,
        name,
        filename=None,
        extra_files=None,
        metadata=None,
        metadata_source_name=None,
        info=None,
        library_folder=None,
        link_data: bool = False,
        primary_data: Optional["DatasetInstance"] = None,
        init_from=None,
        dataset_attributes=None,
        tag_list=None,
        sources=None,
        hashes=None,
        created_from_basename=None,
        final_job_state="ok",
        creating_job_id=None,
        output_name=None,
        storage_callbacks=None,
        purged=False,
    ) -> "DatasetInstance":
        tag_list = tag_list or []
        sources = sources or []
        hashes = hashes or []
        dataset_attributes = dataset_attributes or {}

        # You can initialize a dataset or initialize from a dataset but not both.
        if init_from:
            assert primary_data is None
        if primary_data:
            assert init_from is None

        if metadata_source_name:
            assert init_from is None
        if init_from:
            assert metadata_source_name is None

        if primary_data is not None:
            primary_data.extension = ext
            primary_data.dbkey = dbkey
        else:
            if not library_folder:
                primary_data = self.new_history_dataset(
                    extension=ext,
                    designation=designation,
                    visible=visible,
                    dbkey=dbkey,
                    creating_job_id=creating_job_id,
                )
                self.persist_object(primary_data)
            else:
                primary_data = self.new_library_dataset(library_folder, name=name, extension=ext, dbkey=dbkey)
        primary_data.state = final_job_state
        if final_job_state == JobState.ERROR and not self.get_implicit_collection_jobs_association_id():
            primary_data.visible = True

        if metadata:
            for key, value in metadata.items():
                metadata_element = primary_data.datatype.metadata_spec.get(key)
                if metadata_element and metadata_element.set_in_upload:
                    setattr(primary_data.metadata, key, value)

        assert primary_data.dataset is not None
        for source_dict in sources:
            primary_data.dataset.sources.append(self.new_dataset_source(source_dict))

        for hash_dict in hashes:
            primary_data.dataset.hashes.append(self.new_dataset_hash(hash_dict))

        if created_from_basename is not None:
            primary_data.created_from_basename = created_from_basename

        if tag_list:
            job = self.get_job()
            self.tag_handler.add_tags_from_list(job and job.user, primary_data, tag_list, flush=False)

        # If match specified a name use otherwise generate one from
        # designation.
        if name is not None:
            primary_data.name = name

        # Copy metadata from one of the inputs if requested.
        if metadata_source_name:
            metadata_source = self.metadata_source_provider.get_metadata_source(metadata_source_name)
            primary_data.init_meta(copy_from=metadata_source)
        elif init_from:
            metadata_source = init_from
            primary_data.init_meta(copy_from=init_from)
            # when coming from primary dataset - respect pattern of output - this makes sense
            primary_data.dbkey = dbkey
        else:
            primary_data.init_meta()

        if info is not None:
            primary_data.info = info

        if purged:
            primary_data.dataset.purged = True
            primary_data.purged = True
        if filename and not purged:
            if storage_callbacks is None:
                self.finalize_storage(
                    primary_data=primary_data,
                    dataset_attributes=dataset_attributes,
                    extra_files=extra_files,
                    filename=filename,
                    link_data=link_data,
                    output_name=output_name,
                    init_from=init_from,
                )
            else:
                storage_callbacks.append(
                    lambda: self.finalize_storage(
                        primary_data=primary_data,
                        dataset_attributes=dataset_attributes,
                        extra_files=extra_files,
                        filename=filename,
                        link_data=link_data,
                        output_name=output_name,
                        init_from=init_from,
                    )
                )
        return primary_data

    def finalize_storage(
        self,
        primary_data: "DatasetInstance",
        dataset_attributes,
        extra_files,
        filename,
        link_data: bool,
        output_name,
        init_from,
    ):
        assert primary_data.dataset is not None
        if primary_data.dataset.purged:
            # metadata won't be set, maybe we should do that, then purge ?
            primary_data.dataset.file_size = Decimal(0)
            primary_data.dataset.total_size = Decimal(0)
            return
        if not link_data:
            ensure_path_in_directory(filename, self.job_working_directory)
        if extra_files:
            extra_files = safe_path_from_directory(extra_files, self.job_working_directory)
            if dataset_attributes and dataset_attributes.get("ext"):
                # Set later as well, but the layout depends on it and must be settled first.
                primary_data.extension = dataset_attributes["ext"]
            datatype = primary_data.datatype
            if isinstance(datatype, Directory):
                # Settle the layout while the files are still in the job's directory.
                datatype.groom_directory_content(extra_files)
        # Move data from temp location to dataset location
        if not link_data:
            dataset = primary_data.dataset
            object_store_id = self.override_object_store_id(output_name)
            if object_store_id:
                dataset.object_store_id = object_store_id
            assert self.object_store
            self.object_store.update_from_file(dataset, file_name=filename, create=True)
        else:
            primary_data.link_to(filename)
        if extra_files:
            assert self.object_store
            persist_extra_files(self.object_store, extra_files, primary_data)
            primary_data.set_size()
        else:
            # We are sure there are no extra files, so optimize things that follow by settting total size also.
            primary_data.set_size(no_extra_files=True)

        if init_from:
            self.permission_provider.copy_dataset_permissions(init_from, primary_data)
        else:
            self.permission_provider.set_default_hda_permissions(primary_data)

        # TODO: this might run set_meta after copying the file to the object store, which could be inefficient if job working directory is closer to the node.
        self.set_datasets_metadata(datasets=[primary_data], datasets_attributes=[dataset_attributes])

    def set_datasets_metadata(self, datasets, datasets_attributes=None, overwrite: bool = True):
        datasets_attributes = datasets_attributes or [{} for _ in datasets]
        for primary_data, dataset_attributes in zip(datasets, datasets_attributes):
            # add tool/metadata provided information
            if dataset_attributes:
                # TODO: discover_files should produce a match that encorporates this -
                # would simplify ToolProvidedMetadata interface and eliminate this
                # crap path.
                dataset_att_by_name = dict(ext="extension")
                for att_set in ["name", "info", "ext", "dbkey"]:
                    dataset_att_name = dataset_att_by_name.get(att_set, att_set)
                    setattr(
                        primary_data,
                        dataset_att_name,
                        dataset_attributes.get(att_set, getattr(primary_data, dataset_att_name)),
                    )

            try:
                metadata_dict = dataset_attributes.get("metadata", None)
                if metadata_dict:
                    if "dbkey" in dataset_attributes:
                        metadata_dict["dbkey"] = dataset_attributes["dbkey"]
                    # branch tested with tool_provided_metadata_3 / tool_provided_metadata_10
                    primary_data.metadata.from_JSON_dict(
                        json_dict=metadata_dict, metadata_tmp_files_dir=self.metadata_tmp_files_dir
                    )
                else:
                    primary_data.set_meta(overwrite=overwrite)
            except Exception:
                if primary_data.state == DatasetState.OK:
                    primary_data.state = DatasetState.FAILED_METADATA
                log.exception("Exception occured while setting metdata")

            try:
                primary_data.set_peek()
            except Exception:
                log.exception("Exception occured while setting dataset peek")

            primary_data.set_total_size()

    def populate_collection_elements(
        self,
        collection,
        root_collection_builder: "BoundCollectionBuilder",
        discovered_files: Iterable["DiscoveredResult"],
        name=None,
        metadata_source_name=None,
        final_job_state="ok",
        change_datatype_actions=None,
    ):
        # TODO: allow configurable sorting.
        #    <sort by="lexical" /> <!-- default -->
        #    <sort by="reverse_lexical" />
        #    <sort regex="example.(\d+).fastq" by="1:numerical" />
        #    <sort regex="part_(\d+)_sample_([^_]+).fastq" by="2:lexical,1:numerical" />
        if name is None:
            name = "unnamed output"
        if change_datatype_actions is None:
            change_datatype_actions = {}
        if self.flush_per_n_datasets and self.flush_per_n_datasets > 0:
            for chunk in chunk_iterable(discovered_files, size=self.flush_per_n_datasets):
                self._populate_elements(
                    chunk=chunk,
                    name=name,
                    root_collection_builder=root_collection_builder,
                    metadata_source_name=metadata_source_name,
                    final_job_state=final_job_state,
                    change_datatype_actions=change_datatype_actions,
                )
                if len(chunk) == self.flush_per_n_datasets:
                    # In most cases we don't need to flush, that happens in the caller.
                    # Only flush here for saving memory.
                    root_collection_builder.populate_partial()
                    self.flush()
        else:
            self._populate_elements(
                chunk=discovered_files,
                name=name,
                root_collection_builder=root_collection_builder,
                metadata_source_name=metadata_source_name,
                final_job_state=final_job_state,
                change_datatype_actions=change_datatype_actions,
            )

    def _populate_elements(
        self,
        chunk: Iterable["DiscoveredResult"],
        name,
        root_collection_builder: "BoundCollectionBuilder",
        metadata_source_name,
        final_job_state,
        change_datatype_actions,
    ):
        element_datasets: dict[str, list[Any]] = {
            "element_identifiers": [],
            "datasets": [],
            "tag_lists": [],
            "paths": [],
            "link_data": [],
            "extra_files": [],
            "rows": [],
        }
        ext_override = change_datatype_actions.get(name)
        for discovered_file in chunk:
            filename = discovered_file.path
            create_dataset_timer = ExecutionTimer()
            fields_match = discovered_file.match
            if not fields_match:
                raise Exception(f"Problem parsing metadata fields for file {filename}")
            element_identifiers = fields_match.element_identifiers
            designation = fields_match.designation
            visible = fields_match.visible
            ext = ext_override or fields_match.ext
            ext = resolve_discovered_extension(ext.lower(), filename, self.datatypes_registry)
            dbkey = fields_match.dbkey
            extra_files = fields_match.extra_files
            # galaxy.tools.parser.output_collection_def.INPUT_DBKEY_TOKEN
            if dbkey == "__input__":
                dbkey = self.input_dbkey

            # Create new primary dataset
            dataset_name = fields_match.name or designation

            link_data = discovered_file.match.link_data

            sources = discovered_file.match.sources
            hashes = discovered_file.match.hashes
            created_from_basename = discovered_file.match.created_from_basename
            effective_state = fields_match.effective_state
            if final_job_state == "ok" and effective_state != "ok":
                final_job_state = effective_state
            dataset = self.create_dataset(
                ext=ext,
                designation=designation,
                visible=visible,
                dbkey=dbkey,
                name=dataset_name,
                metadata_source_name=metadata_source_name,
                link_data=link_data,
                sources=sources,
                hashes=hashes,
                created_from_basename=created_from_basename,
                final_job_state=final_job_state,
            )
            # Storage for elements is finalized in bulk below, so default permissions are applied here.
            self.permission_provider.set_default_hda_permissions(dataset)
            log.debug(
                "(%s) Created dynamic collection dataset for path [%s] with element identifier [%s] for output [%s] %s",
                self.job_id(),
                filename,
                designation,
                name,
                create_dataset_timer,
            )
            element_datasets["element_identifiers"].append(element_identifiers)
            element_datasets["extra_files"].append(extra_files)
            element_datasets["datasets"].append(dataset)
            element_datasets["tag_lists"].append(discovered_file.match.tag_list)
            element_datasets["paths"].append(filename)
            element_datasets["link_data"].append(link_data)
            element_datasets["rows"].append(discovered_file.match.row)

        self.add_tags_to_datasets(datasets=element_datasets["datasets"], tag_lists=element_datasets["tag_lists"])
        try:
            for element_identifiers, dataset, row in zip(
                element_datasets["element_identifiers"], element_datasets["datasets"], element_datasets["rows"]
            ):
                current_builder: CollectionBuilder = root_collection_builder
                for element_identifier in element_identifiers[:-1]:
                    current_builder = current_builder.get_level(element_identifier, row=row)
                    if row:
                        row = None
                current_builder.add_dataset(element_identifiers[-1], dataset, row=row)

                # Associate new dataset with job
                element_identifier_str = ":".join(element_identifiers)
                association_name = f"__new_primary_file_{name}|{element_identifier_str}__"
                self.add_output_dataset_association(association_name, dataset)
        except JobOutputNameTooLongError:
            for dataset in element_datasets["datasets"]:
                dataset.dataset.state = DatasetState.DISCARDED
                dataset.dataset.file_size = 0
            self.add_datasets_to_history(element_datasets["datasets"])
            raise

        add_datasets_timer = ExecutionTimer()
        self.add_datasets_to_history(element_datasets["datasets"])
        self.update_object_store_with_datasets(
            datasets=element_datasets["datasets"],
            paths=element_datasets["paths"],
            link_data=element_datasets["link_data"],
            extra_files=element_datasets["extra_files"],
            output_name=name,
        )
        log.debug(
            "(%s) Add dynamic collection datasets to history for output [%s] %s",
            self.job_id(),
            name,
            add_datasets_timer,
        )
        self.set_datasets_metadata(datasets=element_datasets["datasets"], overwrite=not bool(metadata_source_name))

    def add_tags_to_datasets(self, datasets, tag_lists):
        if any(tag_lists):
            for dataset, tags in zip(datasets, tag_lists):
                self.tag_handler.add_tags_from_list(self.user, dataset, tags, flush=False)

    def update_object_store_with_datasets(
        self,
        datasets: list["DatasetInstance"],
        paths: list[str | None],
        link_data: list[bool],
        extra_files: list[str | None],
        output_name: str,
    ) -> None:
        assert self.object_store
        for dataset, path, link_data_only, extra_file in zip(datasets, paths, link_data, extra_files):
            assert dataset.dataset
            if path and not link_data_only:
                ensure_path_in_directory(path, self.job_working_directory)
            if extra_file:
                extra_file = safe_path_from_directory(extra_file, self.job_working_directory)
            object_store_id = self.override_object_store_id(output_name)
            if object_store_id:
                dataset.dataset.object_store_id = object_store_id

            if link_data_only:
                if path:
                    dataset.link_to(path)
            else:
                # Deferred datasets have no path yet, but still need object-store
                # creation to select a concrete backend and initialize their
                # storage identity.
                self.object_store.update_from_file(dataset.dataset, file_name=path, create=True)
            if extra_file:
                persist_extra_files(self.object_store, extra_file, dataset)
                dataset.set_size()
            elif not link_data_only:
                dataset.set_size(no_extra_files=True)

    @property
    @abc.abstractmethod
    def tag_handler(self):
        """Return a galaxy.model.tags.TagHandler-like object for persisting tags."""

    @property
    @abc.abstractmethod
    def user(self):
        """If bound to a database, return the user the datasets should be created for.

        Return None otherwise.
        """

    @property
    @abc.abstractmethod
    def sa_session(self) -> Union["scoped_session", "SessionlessContext"] | None:
        """If bound to a database, return the SQL Alchemy session.

        Return None otherwise.
        """

    @property
    @abc.abstractmethod
    def permission_provider(self) -> "PermissionProvider":
        """If bound to a database, return the SQL Alchemy session.

        Return None otherwise.
        """

    @property
    @abc.abstractmethod
    def datatypes_registry(self) -> "Registry":
        """Return the registry of the datatypes of the discovered datasets."""

    @abc.abstractmethod
    def new_history_dataset(self, extension: str, designation, visible, dbkey, creating_job_id) -> "DatasetInstance":
        """Return a new history dataset instance with a new dataset."""

    @abc.abstractmethod
    def new_library_dataset(self, library_folder: Any, name, extension: str, dbkey) -> Any:
        """Return a new library dataset instance with a new dataset, added to ``library_folder``.

        They are model objects, or with :class:`galaxy.metadata.output_datasets.OutputsJobContext` objects
        of the metadata process that stand in for them.
        """

    @abc.abstractmethod
    def new_dataset_source(self, source_dict: dict[str, Any]) -> Any:
        """Return a source of a discovered dataset's dataset, as its ``sources`` hold them."""

    @abc.abstractmethod
    def new_dataset_hash(self, hash_dict: dict[str, Any]) -> Any:
        """Return a hash of a discovered dataset's dataset, as its ``hashes`` hold them."""

    @abc.abstractmethod
    def new_collection_builder(self, collection: Any) -> "BoundCollectionBuilder":
        """Return a builder that populates ``collection`` with the datasets discovered for its elements."""

    @abc.abstractmethod
    def get_hda(self, object_id) -> Any:
        """Return the history dataset instance created before the job for the discovered file ``object_id``.

        It is a model object, or with :class:`galaxy.metadata.output_datasets.OutputsJobContext` an output
        of the metadata process that stands in for one, or None.
        """

    def get_implicit_collection_jobs_association_id(self) -> str | None:
        """No-op, no job context."""
        return None

    @property
    @abc.abstractmethod
    def job(self) -> "Job | None":
        """Return associated job object if bound to a job finish context connected to a database."""

    def override_object_store_id(self, output_name: str | None = None) -> str | None:
        """Object store ID to assign to a dataset before populating its contents."""
        job = self.job
        if not job:
            return None
        default_object_store_id = job.object_store_id
        if not output_name:
            return default_object_store_id
        object_store_id_overrides = job.object_store_id_overrides or {}
        return object_store_id_overrides.get(output_name, default_object_store_id)

    @property
    @abc.abstractmethod
    def metadata_source_provider(self) -> "MetadataSourceProvider":
        """Return associated MetadataSourceProvider object."""

    @property
    @abc.abstractmethod
    def object_store(self) -> ObjectStore | None:
        """Return object store to use for populating discovered dataset contents."""

    @property
    @abc.abstractmethod
    def flush_per_n_datasets(self) -> int | None:
        pass

    @property
    def input_dbkey(self) -> str:
        return "?"

    @abc.abstractmethod
    def add_library_dataset_to_folder(self, library_folder, ld):
        """Add library dataset to persisted library folder."""

    @abc.abstractmethod
    def create_library_folder(self, parent_folder: "LibraryFolder", name: str, description: str) -> "LibraryFolder":
        """Create a library folder ready from supplied attributes for supplied parent."""

    @abc.abstractmethod
    def add_output_dataset_association(self, name: str, dataset: "DatasetInstance"):
        """If discovering outputs for a job, persist output dataset association."""

    @abc.abstractmethod
    def add_datasets_to_history(
        self, datasets: list["DatasetInstance"], for_output_dataset: Optional["DatasetInstance"] = None
    ):
        """Add datasets to the history this context points at."""

    def job_id(self):
        return ""

    @abc.abstractmethod
    def persist_object(self, obj):
        """Add the target to the persistence layer."""

    def persist_library_folder(self, library_folder: "LibraryFolder") -> None:
        """Add library folder to sessionless export. Noop for session export."""
        return

    @abc.abstractmethod
    def flush(self):
        """If database bound, flush the persisted objects to ensure IDs."""

    def increment_discovered_file_count(self):
        self.discovered_file_count += 1
        if self.discovered_file_count > self.max_discovered_files:
            raise MaxDiscoveredFilesExceededError(
                f"Job generated more than maximum number ({self.max_discovered_files}) of output datasets"
            )


class PermissionProvider(metaclass=abc.ABCMeta):
    """Interface for working with permissions while importing datasets with ModelPersistenceContext."""

    @property
    def permissions(self):
        return UNSET

    def set_default_hda_permissions(self, primary_data):
        return

    @abc.abstractmethod
    def copy_dataset_permissions(self, init_from, primary_data):
        """Copy dataset permissions from supplied input dataset."""


class UnusedPermissionProvider(PermissionProvider):
    def copy_dataset_permissions(self, init_from, primary_data):
        """Throws NotImplementedError.

        This should only be called as part of job output collection where
        there should be a session available to initialize this from.
        """
        # TODO: what should this do in the sessionless context?
        return


class MetadataSourceProvider(metaclass=abc.ABCMeta):
    """Interface for working with fetching input dataset metadata with ModelPersistenceContext."""

    @abc.abstractmethod
    def get_metadata_source(self, input_name):
        """Get metadata for supplied input_name."""


class UnusedMetadataSourceProvider(MetadataSourceProvider):
    def get_metadata_source(self, input_name):
        """Throws NotImplementedError.

        This should only be called as part of job output collection where
        one can actually collect metadata from inputs, this is unused in the
        context of SessionlessModelPersistenceContext.
        """
        raise NotImplementedError()


class ExportedLibraryFolders:
    """Populate library folders that are written to an export store, which Galaxy imports into existing folders.

    Mixed into the persistence contexts that export, before the :class:`ModelPersistenceContext` they implement.
    """

    # Called as galaxy.model.LibraryFolder is, with name, description and order_id.
    library_folder_class: Callable[..., Any]
    export_store: Any

    def get_library_folder(self, destination: dict[str, Any]) -> Any:
        folder = self.library_folder_class()
        folder.id = destination.get("library_folder_id")
        return folder

    def create_library_folder(self, parent_folder: Any, name: str, description: str) -> Any:
        nested_folder = self.library_folder_class(name=name, description=description, order_id=parent_folder.item_count)
        parent_folder.item_count += 1
        parent_folder.folders.append(nested_folder)
        return nested_folder

    def add_library_dataset_to_folder(self, library_folder: Any, ld: Any) -> None:
        library_folder.datasets.append(ld)
        ld.order_id = library_folder.item_count
        library_folder.item_count += 1

    def persist_library_folder(self, library_folder: Any) -> None:
        assert self.export_store
        self.export_store.export_library_folder(library_folder)


def persist_elements_to_folder(
    model_persistence_context: ModelPersistenceContext, elements, library_folder: "LibraryFolder"
):
    for element in elements:
        if "elements" in element:
            assert "name" in element
            name = element["name"]
            description = element.get("description")
            nested_folder = model_persistence_context.create_library_folder(library_folder, name, description)
            persist_elements_to_folder(model_persistence_context, element["elements"], nested_folder)
        else:
            discovered_file = discovered_file_for_element(element, model_persistence_context)
            fields_match = discovered_file.match
            designation = fields_match.designation
            visible = fields_match.visible
            ext = fields_match.ext
            dbkey = fields_match.dbkey
            link_data = discovered_file.match.link_data

            # Create new primary dataset
            name = fields_match.name or designation

            sources = fields_match.sources
            hashes = fields_match.hashes
            created_from_basename = fields_match.created_from_basename
            effective_state = fields_match.effective_state
            info, state = discovered_file.discovered_state(element, final_job_state=effective_state)
            model_persistence_context.create_dataset(
                ext=ext,
                designation=designation,
                visible=visible,
                dbkey=dbkey,
                name=name,
                filename=discovered_file.path,
                info=info,
                library_folder=library_folder,
                link_data=link_data,
                sources=sources,
                hashes=hashes,
                created_from_basename=created_from_basename,
                final_job_state=state,
            )


def persist_hdas(elements, model_persistence_context: ModelPersistenceContext, final_job_state="ok"):
    # discover files as individual datasets for the target history
    datasets = []
    storage_callbacks: list[Callable] = []

    def collect_elements_for_history(elements):
        for element in elements:
            if "elements" in element:
                collect_elements_for_history(element["elements"])
            else:
                discovered_file = discovered_file_for_element(element, model_persistence_context)
                fields_match = discovered_file.match
                designation = fields_match.designation
                ext = fields_match.ext
                dbkey = fields_match.dbkey
                tag_list = element.get("tags")
                link_data = discovered_file.match.link_data

                # Create new primary dataset
                name = fields_match.name or designation

                hda_id = discovered_file.match.object_id

                primary_dataset = model_persistence_context.get_hda(hda_id) if hda_id else None

                sources = fields_match.sources
                hashes = fields_match.hashes
                created_from_basename = fields_match.created_from_basename
                extra_files = fields_match.extra_files
                visible = fields_match.visible

                info, state = discovered_file.discovered_state(element, final_job_state)
                dataset = model_persistence_context.create_dataset(
                    ext=ext,
                    designation=designation,
                    visible=visible,
                    dbkey=dbkey,
                    name=name,
                    filename=discovered_file.path,
                    extra_files=extra_files,
                    metadata=element.get("metadata"),
                    info=info,
                    tag_list=tag_list,
                    link_data=link_data,
                    primary_data=primary_dataset,
                    sources=sources,
                    hashes=hashes,
                    created_from_basename=created_from_basename,
                    final_job_state=state,
                    storage_callbacks=storage_callbacks,
                )
                dataset.discovered = True  # type: ignore[attr-defined]
                if not hda_id:
                    datasets.append(dataset)

    collect_elements_for_history(elements)
    model_persistence_context.add_datasets_to_history(datasets)
    for callback in storage_callbacks:
        callback()


def get_required_item(from_dict, key, message):
    if key not in from_dict:
        raise RequestParameterInvalidException(message)
    return from_dict[key]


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


def discovered_file_for_element(
    dataset,
    model_persistence_context: ModelPersistenceContext,
    parent_identifiers=None,
    collector=None,
) -> DiscoveredResult:
    model_persistence_context.increment_discovered_file_count()
    parent_identifiers = parent_identifiers or []
    target_directory = discover_target_directory(
        getattr(collector, "directory", None), model_persistence_context.job_working_directory
    )
    filename = dataset.get("filename")
    error_message = dataset.get("error_message")
    if error_message is None:
        if dataset.get("state") == "deferred":
            return DiscoveredDeferredFile(
                collector, JsonCollectedDatasetMatch(dataset, collector, None, parent_identifiers=parent_identifiers)
            )

        # link_data_only is a privileged import capability; ordinary job metadata remains confined.
        if dataset.get("link_data_only"):
            if not model_persistence_context.allows_external_output_paths:
                raise ExternalOutputPathNotAllowedError()
            path = filename
        else:
            path = safe_path_from_directory(filename, target_directory)
        return DiscoveredFile(
            path,
            collector,
            JsonCollectedDatasetMatch(dataset, collector, filename, path=path, parent_identifiers=parent_identifiers),
        )
    else:
        assert "error_message" in dataset
        return DiscoveredFileError(
            dataset["error_message"],
            collector,
            JsonCollectedDatasetMatch(dataset, collector, None, parent_identifiers=parent_identifiers),
        )
