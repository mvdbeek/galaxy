import logging
from abc import (
    ABCMeta,
    abstractmethod,
)
from collections.abc import (
    Iterable,
    Mapping,
)
from typing import (
    Any,
    NamedTuple,
    NoReturn,
)

from galaxy import exceptions

log = logging.getLogger(__name__)

# Dataset instances or dataset collections, by element identifier.
DatasetInstanceMapping = Mapping[str, Any]


class CollectionElementDescription(NamedTuple):
    """An element a collection type generates, which the builder makes an element of the collection of."""

    element_identifier: str
    element: Any
    columns: Any = None


class BaseDatasetCollectionType(metaclass=ABCMeta):
    collection_type: str

    @abstractmethod
    def generate_elements(
        self, dataset_instances: DatasetInstanceMapping, **kwds: Any
    ) -> Iterable[CollectionElementDescription]:
        """Describe the elements of a collection of this type of the supplied
        dataset instances or throw exception if this is not a valid collection
        of the specified type.
        """

    def _validation_failed(self, message: str) -> NoReturn:
        raise exceptions.ObjectAttributeInvalidException(message)
