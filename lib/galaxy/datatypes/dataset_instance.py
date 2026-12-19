"""What a dataset instance asks of its dataset and its datatype."""

import logging
from decimal import Decimal
from typing import (
    Any,
    cast,
    Literal,
    overload,
    TYPE_CHECKING,
)

from galaxy.datatypes.metadata import MetadataCollection
from galaxy.util import nice_size as format_size

if TYPE_CHECKING:
    from galaxy.datatypes.data import Data
    from galaxy.datatypes.protocols import DatasetProtocol
    from galaxy.datatypes.registry import Registry
    from galaxy.objectstore.dataset_files import DatasetFiles

log = logging.getLogger(__name__)


class UsesDatasetAndDatatype:
    """Size, peek, mimetype and dbkey of a dataset instance, from its dataset and its datatype.

    ``galaxy.model.DatasetInstance`` inherits it. It does not need the model, so the metadata
    process can set metadata on the outputs it exports without importing ``galaxy.model``
    (see ``galaxy.metadata.output_datasets.OutputDataset``).
    """

    dataset: "DatasetFiles | None"
    extension: str
    _metadata: Any
    _metadata_collection: MetadataCollection

    def _new_metadata_collection(self) -> MetadataCollection:
        return MetadataCollection(self)

    @property
    def metadata(self) -> MetadataCollection:
        # using weakref to store parent (to prevent circ ref),
        #   does a Session.clear() cause parent to be invalidated, while still copying over this non-database attribute?
        if not hasattr(self, "_metadata_collection") or self._metadata_collection.parent != self:
            self._metadata_collection = self._new_metadata_collection()
        return self._metadata_collection

    @metadata.setter
    def metadata(self, bunch: Any) -> None:
        # Needs to accept a MetadataCollection, a bunch, or a dict
        self._metadata = self.metadata.make_dict_copy(bunch)

    @property
    def datatypes_registry(self) -> "Registry":
        """The registry of the datatypes the instance's extension names."""
        raise NotImplementedError()

    @property
    def _dataset_files(self) -> "DatasetFiles":
        dataset = self.dataset
        assert dataset is not None, "The dataset instance has no dataset"
        return dataset

    @property
    def ext(self) -> str:
        return self.extension

    @property
    def datatype(self) -> "Data":
        return self.datatypes_registry.get_datatype_by_extension_or_default(self.extension)

    def get_dbkey(self) -> str:
        dbkey = self.metadata.dbkey
        if not isinstance(dbkey, list):
            dbkey = [dbkey]
        if dbkey in [[None], []]:
            return "?"
        first_dbkey: str = dbkey[0]
        return first_dbkey

    def set_dbkey(self, value: str | list[str]) -> None:
        if "dbkey" in self.datatype.metadata_spec:
            if not isinstance(value, list):
                self.metadata.dbkey = [value]

    dbkey = property(get_dbkey, set_dbkey)

    def get_created_from_basename(self) -> str | None:
        return self._dataset_files.created_from_basename

    def set_created_from_basename(self, created_from_basename: str | None) -> None:
        if self._dataset_files.created_from_basename is not None:
            raise Exception("Underlying dataset already has a created_from_basename set.")
        self._dataset_files.created_from_basename = created_from_basename

    created_from_basename = property(get_created_from_basename, set_created_from_basename)

    @property
    def extra_files_path(self) -> str:
        extra_files_path: str = self._dataset_files.extra_files_path
        return extra_files_path

    def extra_files_path_exists(self) -> bool:
        return self._dataset_files.extra_files_path_exists()

    @overload
    def get_size(self, nice_size: Literal[False] = False, calculate_size: bool = True) -> int: ...

    @overload
    def get_size(self, nice_size: Literal[True], calculate_size: bool = True) -> str: ...

    def get_size(self, nice_size: bool = False, calculate_size: bool = True) -> int | str:
        """Returns the size of the data on disk"""
        size = self._dataset_files.get_size(calculate_size=calculate_size)
        return format_size(size) if nice_size else size

    def set_size(self, no_extra_files: bool = False) -> None:
        """Sets and gets the size of the data on disk"""
        self._dataset_files.set_size(no_extra_files=no_extra_files)

    def set_total_size(self) -> Decimal | int:
        return self._dataset_files.set_total_size()

    def has_data(self) -> bool:
        """Detects whether there is any data"""
        return self._dataset_files.has_data()

    def get_mime(self) -> str:
        """Returns the mime type of the data"""
        try:
            mimetype: str = self.datatypes_registry.get_mimetype_by_extension(self.extension.lower())
            return mimetype
        except AttributeError:
            # extension is None
            return "data"

    def init_meta(self, copy_from: Any = None) -> None:
        self.datatype.init_meta(cast("DatasetProtocol", self), copy_from=copy_from)

    def set_meta(self, **kwd: Any) -> None:
        self.datatype.set_meta(cast("DatasetProtocol", self), **kwd)

    def change_datatype(self, new_ext: str) -> None:
        self.datatypes_registry.change_datatype(self, new_ext)

    def set_peek(self, line_count: int | None = None, **kwd: Any) -> None:
        dataset = cast("DatasetProtocol", self)
        try:
            # Certain datatype's set_peek methods contain a line_count argument
            return self.datatype.set_peek(dataset, line_count=line_count, **kwd)
        except TypeError:
            # ... and others don't
            return self.datatype.set_peek(dataset, **kwd)
        except Exception:
            # Never fail peek setting, but do log exception so datatype logic can be fixed
            log.exception("Setting peek failed")
