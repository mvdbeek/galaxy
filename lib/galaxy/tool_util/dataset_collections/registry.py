from .types import (
    BaseDatasetCollectionType,
    paired,
    paired_or_unpaired,
    record,
    sample_sheet,
)
from .types.list import ListDatasetCollectionType

PLUGIN_CLASSES: list[type[BaseDatasetCollectionType]] = [
    ListDatasetCollectionType,
    paired.PairedDatasetCollectionType,
    record.RecordDatasetCollectionType,
    paired_or_unpaired.PairedOrUnpairedDatasetCollectionType,
    sample_sheet.SampleSheetDatasetCollectionType,
]


class DatasetCollectionTypesRegistry:
    def __init__(self) -> None:
        self.__plugins = {p.collection_type: p() for p in PLUGIN_CLASSES}

    def get(self, plugin_type: str) -> BaseDatasetCollectionType:
        return self.__plugins[plugin_type]


DATASET_COLLECTION_TYPES_REGISTRY = DatasetCollectionTypesRegistry()
