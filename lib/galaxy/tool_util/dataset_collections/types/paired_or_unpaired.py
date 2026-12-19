from collections.abc import Iterable
from typing import Any

from galaxy.exceptions import RequestParameterInvalidException
from . import (
    BaseDatasetCollectionType,
    CollectionElementDescription,
    DatasetInstanceMapping,
)
from .paired import (
    FORWARD_IDENTIFIER,
    REVERSE_IDENTIFIER,
)

SINGLETON_IDENTIFIER = "unpaired"


class PairedOrUnpairedDatasetCollectionType(BaseDatasetCollectionType):
    """ """

    collection_type = "paired_or_unpaired"

    def generate_elements(
        self, dataset_instances: DatasetInstanceMapping, **kwds: Any
    ) -> Iterable[CollectionElementDescription]:
        num_datasets = len(dataset_instances)
        if num_datasets > 2 or num_datasets < 1:
            raise RequestParameterInvalidException(
                "Incorrect number of datasets - 1 or 2 datasets is required to create a paired_or_unpaired collection"
            )

        if num_datasets == 2:
            if forward_dataset := dataset_instances.get(FORWARD_IDENTIFIER):
                yield CollectionElementDescription(FORWARD_IDENTIFIER, forward_dataset)
            if reverse_dataset := dataset_instances.get(REVERSE_IDENTIFIER):
                yield CollectionElementDescription(REVERSE_IDENTIFIER, reverse_dataset)
        else:
            if single_datasets := dataset_instances.get(SINGLETON_IDENTIFIER):
                yield CollectionElementDescription(SINGLETON_IDENTIFIER, single_datasets)
