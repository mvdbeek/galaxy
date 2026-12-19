"""The job context the metadata process discovers outputs with when it sets metadata with the model.

It is in a module of its own because defining it imports the model, which the metadata process
does not import when it sets metadata without the model.
"""

from typing import (
    Any,
    Optional,
    TYPE_CHECKING,
)

from galaxy.job_execution.model_discovery import SessionlessModelPersistenceContext
from galaxy.job_execution.output_collect import (
    BaseJobContext,
    MetadataProcessJobContext,
)
from galaxy.model import (
    DatasetCollection,
    HistoryDatasetCollectionAssociation,
)
from galaxy.model.store import SessionlessContext
from galaxy.objectstore import ObjectStore
from galaxy.tool_util.provided_metadata import BaseToolProvidedMetadata

if TYPE_CHECKING:
    from galaxy.model import Job
    from galaxy.model.store import (
        BaseDirectoryImportModelStore,
        DirectoryModelExportStore,
    )
    from galaxy.schema.states import JobState


class SessionlessJobContext(MetadataProcessJobContext, SessionlessModelPersistenceContext, BaseJobContext):
    export_store: Optional["DirectoryModelExportStore"]

    def __init__(
        self,
        metadata_params: dict[str, Any],
        tool_provided_metadata: BaseToolProvidedMetadata,
        object_store: ObjectStore | None,
        export_store: Optional["DirectoryModelExportStore"],
        import_store: "BaseDirectoryImportModelStore",
        working_directory: str,
        final_job_state: "JobState",
        max_discovered_files: int | None,
        job: Optional["Job"] = None,
    ) -> None:
        super().__init__(object_store, export_store, working_directory)
        self.import_store = import_store
        self._init_from_metadata_params(
            metadata_params, tool_provided_metadata, final_job_state, max_discovered_files, job
        )

    @property
    def sa_session(self) -> SessionlessContext:
        sa_session = self.import_store.sa_session
        assert isinstance(sa_session, SessionlessContext)
        return sa_session

    def get_hdca(self, object_id: str | int) -> HistoryDatasetCollectionAssociation:
        hdca: HistoryDatasetCollectionAssociation = self.sa_session.query(HistoryDatasetCollectionAssociation).find(
            int(object_id)
        )
        if hdca:
            self.add_dataset_collection(hdca)
        return hdca

    def add_dataset_collection(self, collection: DatasetCollection | HistoryDatasetCollectionAssociation) -> None:
        export_store = self.export_store
        assert export_store
        export_store.add_dataset_collection(collection)
        for collection_dataset in collection.dataset_instances:
            export_store.add_dataset(collection_dataset, include_files=True)
            export_store.collection_datasets.add(collection_dataset.id)
