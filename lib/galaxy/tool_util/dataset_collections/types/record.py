from collections.abc import Iterable
from typing import Any

from galaxy.exceptions import RequestParameterMissingException
from . import (
    BaseDatasetCollectionType,
    CollectionElementDescription,
    DatasetInstanceMapping,
)


class RecordDatasetCollectionType(BaseDatasetCollectionType):
    """Arbitrary CWL-style record type."""

    collection_type = "record"

    def generate_elements(
        self, dataset_instances: DatasetInstanceMapping, **kwds: Any
    ) -> Iterable[CollectionElementDescription]:
        fields = kwds.get("fields", None)
        if fields is None:
            raise RequestParameterMissingException("Missing or null parameter 'fields' required for record types.")
        if len(dataset_instances) != len(fields):
            self._validation_failed("Supplied element do not match fields.")
        index = 0
        for identifier, element in dataset_instances.items():
            field = fields[index]
            if field["name"] != identifier:
                self._validation_failed("Supplied element do not match fields.")

            # TODO: validate type and such.
            yield CollectionElementDescription(identifier, element)
            index += 1

    def prototype_element_identifiers(self, fields: list[dict[str, Any]] | None = None, **kwds: Any) -> Iterable[str]:
        if fields is None:
            raise RequestParameterMissingException("Missing or null parameter 'fields' required for record types.")
        for field in fields:
            name = field.get("name", None)
            assert name
            assert field.get("type", "File")  # NS: this assert doesn't make sense as it is
            yield name
