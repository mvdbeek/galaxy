from collections.abc import Iterable
from typing import Any

from . import (
    BaseDatasetCollectionType,
    CollectionElementDescription,
    DatasetInstanceMapping,
)


class ListDatasetCollectionType(BaseDatasetCollectionType):
    """A flat list of named elements."""

    collection_type = "list"

    def generate_elements(
        self, dataset_instances: DatasetInstanceMapping, **kwds: Any
    ) -> Iterable[CollectionElementDescription]:
        for identifier, element in dataset_instances.items():
            yield CollectionElementDescription(identifier, element)
