"""Where the files of a dataset are in its object store, and how large they are."""

import logging
import os
from decimal import Decimal
from typing import (
    Any,
    cast,
    ClassVar,
    Literal,
    overload,
    TYPE_CHECKING,
)
from uuid import UUID

import galaxy.util

if TYPE_CHECKING:
    from galaxy.objectstore import (
        BaseObjectStore,
        ObjectStore,
        ObjectStoreAuth,
    )

log = logging.getLogger(__name__)

# The dataset states (galaxy.schema.states.DatasetState) that the file of a dataset may not exist in yet.
NEW = "new"
QUEUED = "queued"


class DatasetFiles:
    """Locate and measure the file and the extra files of a dataset in its object store.

    ``galaxy.model.Dataset`` inherits it. It does not need the model, so the metadata process
    can find and measure the files of the datasets it exports without importing ``galaxy.model``.
    """

    object_store: ClassVar["BaseObjectStore | None"]
    id: int
    uuid: UUID | str | None
    state: str | None
    purged: bool | None
    external_filename: str | None
    _extra_files_path: str | None
    file_size: Decimal | None
    # 0 until the size of a dataset without a file size is known.
    total_size: Decimal | int | None
    # The extra files directory a job wrote to, which the dataset is not stored by.
    external_extra_files_path: str | None

    @property
    def is_new(self) -> bool:
        return self.state == NEW

    def _assert_object_store_set(self) -> "BaseObjectStore":
        assert self.object_store is not None, "Object Store has not been initialized"
        return self.object_store

    def get_file_name(self, sync_cache: bool = True, auth: "ObjectStoreAuth | None" = None) -> str:
        if self.purged:
            log.warning(f"Attempt to get file name of purged dataset {self.id}")
            return ""
        if not self.external_filename:
            object_store = self._assert_object_store_set()
            if object_store.exists(self):
                file_name = object_store.get_filename(self, sync_cache=sync_cache, auth=auth)
            else:
                file_name = ""
            if not file_name and self.state not in (NEW, QUEUED):
                # Queued datasets can be assigned an object store and have a filename, but they aren't guaranteed to.
                # Anything after queued should have a file name.
                log.warning(f"Failed to determine file name for dataset {self.id} in state {self.state}")
            return file_name
        else:
            filename = self.external_filename
        # Make filename absolute
        return os.path.abspath(filename)

    def set_file_name(self, filename: str | None) -> None:
        if not filename:
            self.external_filename = None
        else:
            self.external_filename = filename

    def get_extra_files_path(self, sync_cache: bool = True) -> str:
        # Unlike get_file_name - external_extra_files_path is not backed by an
        # actual database column so if SA instantiates this object - the
        # attribute won't exist yet.
        external_extra_files_path: str | None = getattr(self, "external_extra_files_path", None)
        if not external_extra_files_path:
            object_store = self._assert_object_store_set()
            if object_store.exists(self, dir_only=True, extra_dir=self._extra_files_rel_path):
                return object_store.get_filename(
                    self, dir_only=True, extra_dir=self._extra_files_rel_path, sync_cache=sync_cache
                )
            return object_store.construct_path(self, dir_only=True, extra_dir=self._extra_files_rel_path, in_cache=True)
        else:
            return os.path.abspath(external_extra_files_path)

    def create_extra_files_path(self) -> None:
        if not self.extra_files_path_exists():
            self._assert_object_store_set().create(self, dir_only=True, extra_dir=self._extra_files_rel_path)

    def set_extra_files_path(self, extra_files_path: str | None) -> None:
        if not extra_files_path:
            self.external_extra_files_path = None
        else:
            self.external_extra_files_path = extra_files_path

    extra_files_path = property(get_extra_files_path, set_extra_files_path)

    def extra_files_path_exists(self) -> bool:
        return self._assert_object_store_set().exists(self, extra_dir=self._extra_files_rel_path, dir_only=True)

    @property
    def store_by(self) -> str | None:
        store_by: str | None = self._assert_object_store_set().get_store_by(self)
        return store_by

    def extra_files_path_name_from(self, object_store: "ObjectStore | None") -> str | None:
        if (store_by := self.store_by) is not None:
            return f"dataset_{getattr(self, store_by)}_files"
        else:
            return None

    @property
    def extra_files_path_name(self) -> str | None:
        return self.extra_files_path_name_from(self.object_store)

    @property
    def _extra_files_rel_path(self) -> str | None:
        return self._extra_files_path or self.extra_files_path_name

    def extra_file_object_store_path_kwargs(self, name: str) -> dict[str, Any]:
        """Where the extra file ``name`` sits in this dataset's object store, as ``get_filename`` takes it."""
        return dict(extra_dir=self._extra_files_rel_path, alt_name=name)

    def list_extra_files(self) -> list[str]:
        """Names of this dataset's extra files, relative to its extra files directory, without pulling them."""
        # The path is None only for an object store that stores by neither id nor uuid.
        return self._assert_object_store_set().list_files(
            self, extra_dir=self._extra_files_rel_path  # type: ignore[arg-type]
        )

    def _calculate_size(self) -> int:
        if self.external_filename:
            try:
                return os.path.getsize(self.external_filename)
            except OSError:
                return 0
        assert self.object_store
        return self.object_store.size(self)

    @overload
    def get_size(self, nice_size: Literal[True], calculate_size: bool = True) -> str: ...

    @overload
    def get_size(self, nice_size: Literal[False] = False, calculate_size: bool = True) -> int: ...

    def get_size(self, nice_size: bool = False, calculate_size: bool = True) -> int | str:
        """Returns the size of the data on disk"""
        if self.file_size:
            if nice_size:
                return galaxy.util.nice_size(self.file_size)
            else:
                return cast(int, self.file_size)
        elif calculate_size:
            # Hopefully we only reach this branch in sessionless mode
            if nice_size:
                return galaxy.util.nice_size(self._calculate_size())
            else:
                return self._calculate_size()
        else:
            return cast(int, self.file_size) or 0

    def set_size(self, no_extra_files: bool = False) -> None:
        """Sets the size of the data on disk.

        If the caller is sure there are no extra files, pass no_extra_files as True to optimize subsequent
        calls to get_total_size or set_total_size - potentially avoiding both a database flush and check against
        the file system.
        """
        if not self.file_size:
            self.file_size = Decimal(self._calculate_size())
            if no_extra_files:
                self.total_size = self.file_size

    def set_total_size(self) -> Decimal | int:
        if self.file_size is None:
            self.set_size()
        self.total_size = self.file_size or 0
        if (rel_path := self._extra_files_rel_path) is not None:
            if self._assert_object_store_set().exists(self, extra_dir=rel_path, dir_only=True):
                for root, _, files in os.walk(self.extra_files_path):
                    self.total_size += sum(
                        os.path.getsize(os.path.join(root, file))
                        for file in files
                        if os.path.exists(os.path.join(root, file))
                    )
        return self.total_size

    def has_data(self) -> bool:
        """Detects whether there is any data"""
        return not self.is_new and self.get_size() > 0
