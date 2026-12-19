from collections.abc import Iterable
from typing import Any

from . import (
    BaseDatasetCollectionType,
    CollectionElementDescription,
    DatasetInstanceMapping,
)

FORWARD_IDENTIFIER = "forward"
REVERSE_IDENTIFIER = "reverse"


class PairedDatasetCollectionType(BaseDatasetCollectionType):
    """
    Paired (left/right) datasets.
    """

    collection_type = "paired"

    def generate_elements(
        self, dataset_instances: DatasetInstanceMapping, **kwds: Any
    ) -> Iterable[CollectionElementDescription]:
        if forward_dataset := dataset_instances.get(FORWARD_IDENTIFIER):
            yield CollectionElementDescription(FORWARD_IDENTIFIER, forward_dataset)
        if reverse_dataset := dataset_instances.get(REVERSE_IDENTIFIER):
            yield CollectionElementDescription(REVERSE_IDENTIFIER, reverse_dataset)

    def prototype_element_identifiers(self, **kwds: Any) -> Iterable[str]:
        yield FORWARD_IDENTIFIER
        yield REVERSE_IDENTIFIER
