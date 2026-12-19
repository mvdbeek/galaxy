"""Build dataset collections of the model, with :mod:`galaxy.tool_util.dataset_collections.builder`."""

from typing import (
    Any,
    Optional,
    TYPE_CHECKING,
)

from galaxy.model import (
    DatasetCollection,
    DatasetCollectionElement,
)
from galaxy.model.orm.util import add_object_to_object_session
from galaxy.tool_util.dataset_collections import builder

if TYPE_CHECKING:
    from galaxy.tool_util.dataset_collections.type_description import CollectionTypeDescription
    from galaxy.tool_util.dataset_collections.types import (
        BaseDatasetCollectionType,
        DatasetInstanceMapping,
    )
    from galaxy.tool_util_models.sample_sheet import SampleSheetRow
    from galaxy.tool_util_models.tool_source import FieldDict


def _add_element(element: DatasetCollectionElement, collection: DatasetCollection) -> None:
    add_object_to_object_session(element, collection)
    # Which adds the element to the collection's elements.
    element.collection = collection


MODEL_COLLECTION_CLASSES = builder.CollectionClasses(
    collection=DatasetCollection,
    element=DatasetCollectionElement,
    add_element=_add_element,
)


def build_collection(
    type: "BaseDatasetCollectionType",
    dataset_instances: "DatasetInstanceMapping",
    collection: DatasetCollection | None = None,
    associated_identifiers: set[str] | None = None,
    fields: str | list["FieldDict"] | None = None,
    column_definitions: Any = None,
    rows: dict[str, Optional["SampleSheetRow"]] | None = None,
) -> DatasetCollection:
    dataset_collection: DatasetCollection = builder.build_collection(
        MODEL_COLLECTION_CLASSES,
        type,
        dataset_instances,
        collection=collection,
        associated_identifiers=associated_identifiers,
        fields=fields,
        column_definitions=column_definitions,
        rows=rows,
    )
    return dataset_collection


class CollectionBuilder(builder.CollectionBuilder):
    """Purely functional builder pattern for building a dataset collection."""

    def __init__(self, collection_type_description: "CollectionTypeDescription") -> None:
        super().__init__(collection_type_description, MODEL_COLLECTION_CLASSES)


class BoundCollectionBuilder(builder.BoundCollectionBuilder):
    """More stateful builder that is bound to a particular model object."""

    def __init__(self, dataset_collection: DatasetCollection):
        super().__init__(dataset_collection, MODEL_COLLECTION_CLASSES)
