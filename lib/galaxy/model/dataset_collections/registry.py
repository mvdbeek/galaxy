from typing import Any

from galaxy import model
from galaxy.tool_util.dataset_collections import registry


class DatasetCollectionTypesRegistry(registry.DatasetCollectionTypesRegistry):
    def prototype(self, plugin_type: str, fields: list[dict[str, Any]] | None = None) -> model.DatasetCollection:
        plugin_type_object = self.get(plugin_type)
        if not hasattr(plugin_type_object, "prototype_element_identifiers"):
            raise Exception(f"Cannot pre-determine structure for collection of type {plugin_type}")

        dataset_collection = model.DatasetCollection()
        for identifier in plugin_type_object.prototype_element_identifiers(fields=fields):
            element = model.DatasetCollectionElement(
                element=model.HistoryDatasetAssociation(),
                element_identifier=identifier,
            )
            element.collection = dataset_collection
        return dataset_collection


DATASET_COLLECTION_TYPES_REGISTRY = DatasetCollectionTypesRegistry()
