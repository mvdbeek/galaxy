"""Build dataset collections of dataset instances, of the classes a :class:`CollectionClasses` names."""

from collections.abc import Callable
from dataclasses import dataclass
from typing import (
    Any,
    Optional,
    TYPE_CHECKING,
)

from galaxy.util.oset import OrderedSet
from .type_description import COLLECTION_TYPE_DESCRIPTION_FACTORY

if TYPE_CHECKING:
    from galaxy.tool_util_models.sample_sheet import SampleSheetRow
    from galaxy.tool_util_models.tool_source import FieldDict
    from .type_description import CollectionTypeDescription
    from .types import (
        BaseDatasetCollectionType,
        DatasetInstanceMapping,
    )


@dataclass(frozen=True)
class CollectionClasses:
    """The classes of the collections and elements a builder builds."""

    # Called with fields and column_definitions, like DatasetCollection.
    collection: type
    # Called with element, element_identifier and columns, like DatasetCollectionElement.
    element: Callable[..., Any]
    # Called with a new element and the collection to add it to.
    add_element: Callable[[Any, Any], None]


def build_collection(
    classes: CollectionClasses,
    type: "BaseDatasetCollectionType",
    dataset_instances: "DatasetInstanceMapping",
    collection: Any = None,
    associated_identifiers: set[str] | None = None,
    fields: str | list["FieldDict"] | None = None,
    column_definitions: Any = None,
    rows: dict[str, Optional["SampleSheetRow"]] | None = None,
) -> Any:
    """
    Build a collection with populated elements
    corresponding to the supplied dataset instances or throw exception if
    this is not a valid collection of the specified type.
    """
    dataset_collection = collection or classes.collection(fields=fields, column_definitions=column_definitions)
    associated_identifiers = associated_identifiers or set()
    set_collection_elements(
        classes, dataset_collection, type, dataset_instances, associated_identifiers, fields=fields, rows=rows
    )
    return dataset_collection


def set_collection_elements(
    classes: CollectionClasses,
    dataset_collection: Any,
    type: "BaseDatasetCollectionType",
    dataset_instances: "DatasetInstanceMapping",
    associated_identifiers: set[str],
    fields: str | list["FieldDict"] | None = None,
    rows: dict[str, Optional["SampleSheetRow"]] | None = None,
) -> Any:
    new_element_keys = OrderedSet(dataset_instances.keys()) - associated_identifiers
    new_dataset_instances = {k: dataset_instances[k] for k in new_element_keys}
    dataset_collection.element_count = dataset_collection.element_count or 0
    element_index = dataset_collection.element_count
    if type.collection_type == "record" and fields == "auto":
        fields = guess_fields(classes, dataset_instances)
    column_definitions = dataset_collection.column_definitions
    for description in type.generate_elements(
        new_dataset_instances, fields=fields, rows=rows, column_definitions=column_definitions
    ):
        element = classes.element(
            element=description.element,
            element_identifier=description.element_identifier,
            columns=description.columns,
        )
        element.element_index = element_index
        classes.add_element(element, dataset_collection)

        element_index += 1
        assert element.element_identifier
        associated_identifiers.add(element.element_identifier)

    dataset_collection.element_count = element_index
    return dataset_collection


def guess_fields(classes: CollectionClasses, dataset_instances: "DatasetInstanceMapping") -> list["FieldDict"]:
    fields: list[FieldDict] = []
    for identifier, element in dataset_instances.items():
        if isinstance(element, classes.collection):
            return []
        else:
            fields.append({"type": "File", "name": identifier})

    return fields


ElementsDict = dict[str, Any]


class CollectionBuilder:
    """Purely functional builder pattern for building a dataset collection."""

    _current_elements: ElementsDict
    _current_row_data: dict[str, Optional["SampleSheetRow"]] = {}

    def __init__(self, collection_type_description: "CollectionTypeDescription", classes: CollectionClasses) -> None:
        self._collection_type_description = collection_type_description
        self._classes = classes
        self._current_elements = {}
        self._current_row_data = {}

        # Store collection here so we don't recreate the collection all the time
        self.collection: Any = None
        self.associated_identifiers: set[str] = set()

    def replace_elements_in_collection(
        self,
        template_collection: Any,
        replacement_dict: dict[Any, Any],
    ) -> None:
        self._current_elements = self._replace_elements_in_collection(
            template_collection=template_collection,
            replacement_dict=replacement_dict,
        )

    def _replace_elements_in_collection(
        self,
        template_collection: Any,
        replacement_dict: dict[Any, Any],
    ) -> ElementsDict:
        elements: ElementsDict = {}
        for element in template_collection.elements:
            assert element.element_identifier
            if element.child_collection:
                collection_builder = CollectionBuilder(
                    self._collection_type_description.child_collection_type_description(), self._classes
                )
                collection_builder.replace_elements_in_collection(
                    template_collection=element.child_collection, replacement_dict=replacement_dict
                )
                elements[element.element_identifier] = collection_builder
            else:
                assert element.element_object is not None
                elements[element.element_identifier] = replacement_dict.get(
                    element.element_object, element.element_object
                )
        return elements

    def get_level(self, identifier: str, row: Optional["SampleSheetRow"] = None) -> "CollectionBuilder":
        if not self._nested_collection:
            message_template = "Cannot add nested collection to collection of type [%s]"
            message = message_template % (self._collection_type_description)
            raise AssertionError(message)
        if identifier in self._current_elements:
            subcollection_builder = self._current_elements[identifier]
            assert isinstance(subcollection_builder, CollectionBuilder)
        else:
            subcollection_builder = CollectionBuilder(self._subcollection_type_description, self._classes)
            self._current_elements[identifier] = subcollection_builder
            self._current_row_data[identifier] = row
        return subcollection_builder

    def add_dataset(self, identifier: str, dataset_instance: Any, row: Optional["SampleSheetRow"] = None) -> None:
        self._current_elements[identifier] = dataset_instance
        self._current_row_data[identifier] = row

    def build_elements(self) -> "DatasetInstanceMapping":
        elements = self._current_elements
        if self._nested_collection:
            new_elements = {}
            for identifier, element in elements.items():
                assert isinstance(element, CollectionBuilder)
                new_elements[identifier] = element.build()
            return new_elements
        else:
            self._current_elements = {}
            return elements

    def build_elements_and_rows(
        self,
    ) -> tuple["DatasetInstanceMapping", dict[str, Optional["SampleSheetRow"]] | None]:
        row_data = self._current_row_data
        self._current_row_data = {}
        return self.build_elements(), row_data

    def build(self) -> Any:
        type_plugin = self._collection_type_description.rank_type_plugin()
        elements, rows = self.build_elements_and_rows()
        self.collection = build_collection(
            self._classes, type_plugin, elements, self.collection, self.associated_identifiers, rows=rows
        )
        assert self.collection
        self.collection.collection_type = self._collection_type_description.collection_type
        return self.collection

    @property
    def _subcollection_type_description(self) -> "CollectionTypeDescription":
        description: CollectionTypeDescription = self._collection_type_description.subcollection_type_description()
        return description

    @property
    def _nested_collection(self) -> bool:
        return bool(self._collection_type_description.has_subcollections())


class BoundCollectionBuilder(CollectionBuilder):
    """More stateful builder that is bound to a particular collection."""

    def __init__(self, dataset_collection: Any, classes: CollectionClasses) -> None:
        self.dataset_collection = dataset_collection
        if dataset_collection.populated:
            raise Exception("Cannot reset elements of an already populated dataset collection.")
        collection_type = dataset_collection.collection_type
        collection_type_description = COLLECTION_TYPE_DESCRIPTION_FACTORY.for_collection_type(collection_type)
        super().__init__(collection_type_description, classes)

    def populate_partial(self) -> None:
        elements, rows = self.build_elements_and_rows()
        type_plugin = self._collection_type_description.rank_type_plugin()
        set_collection_elements(
            self._classes, self.dataset_collection, type_plugin, elements, self.associated_identifiers, rows=rows
        )

    def populate(self) -> None:
        self.populate_partial()
        self.dataset_collection.mark_as_populated()
