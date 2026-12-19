from collections.abc import Iterable
from typing import (
    Any,
    cast,
)

from galaxy.exceptions import RequestParameterMissingException
from galaxy.tool_util_models.sample_sheet import SampleSheetRow
from . import (
    BaseDatasetCollectionType,
    CollectionElementDescription,
    DatasetInstanceMapping,
)
from .sample_sheet_util import validate_row


class SampleSheetDatasetCollectionType(BaseDatasetCollectionType):
    """A flat list of named elements starting rows with column metadata."""

    collection_type = "sample_sheet"

    def generate_elements(
        self, dataset_instances: DatasetInstanceMapping, **kwds: Any
    ) -> Iterable[CollectionElementDescription]:
        rows = cast(dict[str, SampleSheetRow | None] | None, kwds.get("rows", None))
        column_definitions = kwds.get("column_definitions", None)
        if not column_definitions:
            rows = rows if rows is not None else dict.fromkeys(dataset_instances)
        else:
            if rows is None:
                raise RequestParameterMissingException(
                    "Missing or null parameter 'rows' required for 'sample_sheet' collection types."
                )
            if len(dataset_instances) != len(rows):
                self._validation_failed("Supplied element do not match 'rows'.")

        all_element_identifiers = list(dataset_instances.keys())
        for identifier, element in dataset_instances.items():
            columns = rows.get(identifier)
            validate_row(columns, column_definitions, all_element_identifiers)
            yield CollectionElementDescription(identifier, element, columns)
