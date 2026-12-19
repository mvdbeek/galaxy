"""Find the files a job wrote for the outputs it discovers.

A tool describes how to discover the files of an output with ``discover_datasets``
(:mod:`galaxy.tool_util.parser.output_collection_def`): by a pattern matched against
the files in the job's working directory, or from the datasets the job lists in its
``galaxy.json`` (:mod:`galaxy.tool_util.provided_metadata`). This module finds those
files and what their names or entries say about the datasets to create for them.
Creating the datasets is up to :mod:`galaxy.job_execution.dataset_discovery`.
"""

import operator
import os
import re
from collections.abc import (
    Callable,
    Iterable,
    Iterator,
    Sequence,
)
from typing import (
    Any,
    NamedTuple,
    Protocol,
)

from galaxy.tool_util.parser.output_collection_def import (
    DatasetCollectionDescription,
    DEFAULT_DATASET_COLLECTOR_DESCRIPTION,
    ToolProvidedMetadataDatasetCollection,
)
from galaxy.tool_util.provided_metadata import BaseToolProvidedMetadata
from galaxy.util import StrPath
from galaxy.util.job_output_paths import (
    ensure_path_in_directory,
    safe_path_from_directory,
)

DATASET_ID_TOKEN = "DATASET_ID"


class HasId(Protocol):
    """What a pattern matches files for: the dataset instance of an output, or its collection."""

    id: Any


class ToolMetadataDatasetCollector:
    def __init__(self, dataset_collection_description: DatasetCollectionDescription) -> None:
        self.discover_via = dataset_collection_description.discover_via
        self.default_dbkey = dataset_collection_description.default_dbkey
        self.default_ext = dataset_collection_description.default_ext
        self.default_visible = dataset_collection_description.default_visible
        self.directory = dataset_collection_description.directory
        self.assign_primary_output = dataset_collection_description.assign_primary_output


class DatasetCollector:
    def __init__(self, dataset_collection_description: Any) -> None:
        self.discover_via = dataset_collection_description.discover_via
        # dataset_collection_description is an abstract description
        # built from the tool parsing module - see galaxy.tool_util.parser.output_collection_def
        self.sort_key = dataset_collection_description.sort_key
        self.sort_reverse = dataset_collection_description.sort_reverse
        self.sort_comp = dataset_collection_description.sort_comp
        self.pattern: str = dataset_collection_description.pattern
        self.default_dbkey = dataset_collection_description.default_dbkey
        self.default_ext = dataset_collection_description.default_ext
        self.default_visible = dataset_collection_description.default_visible
        self.directory = dataset_collection_description.directory
        self.assign_primary_output = dataset_collection_description.assign_primary_output
        self.recurse = dataset_collection_description.recurse
        self.match_relative_path = dataset_collection_description.match_relative_path

    def _pattern_for_dataset(self, dataset_instance: HasId | None = None) -> str:
        token_replacement = r"\d+"
        if dataset_instance:
            token_replacement = str(dataset_instance.id)
        return self.pattern.replace(DATASET_ID_TOKEN, token_replacement)

    def match(
        self,
        dataset_instance: HasId | None,
        filename: str,
        path: str | None = None,
        parent_paths: list[str] | None = None,
    ) -> "RegexCollectedDatasetMatch | None":
        pattern = self._pattern_for_dataset(dataset_instance)
        if self.match_relative_path and parent_paths:
            filename = os.path.join(*parent_paths, filename)
        match_object = None
        if re_match := re.match(pattern, filename):
            match_object = RegexCollectedDatasetMatch(re_match, self, filename, path=path)
        return match_object

    def sort(self, matches: Iterable["RegexCollectedDatasetMatch"]) -> list["RegexCollectedDatasetMatch"]:
        reverse = self.sort_reverse
        sort_key = self.sort_key
        sort_comp = self.sort_comp
        assert sort_key in ["filename", "dbkey", "name", "designation"]
        assert sort_comp in ["lexical", "numeric"]
        key: Callable[[RegexCollectedDatasetMatch], Any] = operator.attrgetter(sort_key)
        if sort_comp == "numeric":
            key = _compose(int, key)

        return sorted(matches, key=key, reverse=reverse)


def _compose(f: Callable[[Any], Any], g: Callable[[Any], Any]) -> Callable[[Any], Any]:
    return lambda x: f(g(x))


CollectorT = DatasetCollector | ToolMetadataDatasetCollector

DEFAULT_DATASET_COLLECTOR = DatasetCollector(DEFAULT_DATASET_COLLECTOR_DESCRIPTION)
DEFAULT_TOOL_PROVIDED_DATASET_COLLECTOR = ToolMetadataDatasetCollector(ToolProvidedMetadataDatasetCollection())


def dataset_collector(dataset_collection_description: DatasetCollectionDescription) -> CollectorT:
    if dataset_collection_description is DEFAULT_DATASET_COLLECTOR_DESCRIPTION:
        # Use 'is' and 'in' operators, so lets ensure this is
        # treated like a singleton.
        return DEFAULT_DATASET_COLLECTOR
    else:
        if dataset_collection_description.discover_via == "pattern":
            return DatasetCollector(dataset_collection_description)
        else:
            return ToolMetadataDatasetCollector(dataset_collection_description)


class JsonCollectedDatasetMatch:
    def __init__(
        self,
        as_dict: dict[str, Any],
        collector: CollectorT | None,
        filename: str | None,
        path: str | None = None,
        parent_identifiers: list[str] | None = None,
    ) -> None:
        parent_identifiers = parent_identifiers or []
        self.as_dict = as_dict
        self.collector = collector
        self.filename = filename
        self.path = path
        self._parent_identifiers = parent_identifiers

    @property
    def designation(self) -> Any:
        # If collecting nested collection, grab identifier_0,
        # identifier_1, etc... and join on : to build designation.
        if element_identifiers := self.raw_element_identifiers:
            return ":".join(element_identifiers)
        elif "designation" in self.as_dict:
            return self.as_dict.get("designation")
        elif "name" in self.as_dict:
            return self.as_dict.get("name")
        else:
            return None

    @property
    def element_identifiers(self) -> list[Any]:
        return self._parent_identifiers + (self.raw_element_identifiers or [self.designation])

    @property
    def raw_element_identifiers(self) -> list[Any]:
        identifiers = []
        i = 0
        while True:
            key = f"identifier_{i}"
            if key in self.as_dict:
                identifiers.append(self.as_dict.get(key))
            else:
                break
            i += 1

        return identifiers

    @property
    def name(self) -> Any:
        """Return name or None if not defined by the discovery pattern."""
        return self.as_dict.get("name")

    @property
    def dbkey(self) -> str:
        dbkey: str = self.as_dict.get("dbkey", self.collector and self.collector.default_dbkey or "?")
        return dbkey

    @property
    def ext(self) -> str:
        # A named group that did not participate in the regex match shows up
        # in ``groupdict()`` with a value of ``None``; treat that like a
        # pattern without an ``ext`` group and fall back to the collector
        # default extension.
        ext: str | None = self.as_dict.get("ext")
        if not ext:
            return self.collector and self.collector.default_ext or "data"
        return ext

    @property
    def visible(self) -> bool:
        try:
            visible: str = self.as_dict["visible"]
            return visible.lower() == "visible"
        except KeyError:
            if self.collector and self.collector.default_visible is not None:
                return self.collector.default_visible
            return True

    @property
    def link_data(self) -> bool:
        return bool(self.as_dict.get("link_data_only", False))

    @property
    def tag_list(self) -> list[str]:
        tags: list[str] = self.as_dict.get("tags", [])
        return tags

    @property
    def object_id(self) -> Any:
        return self.as_dict.get("object_id", None)

    @property
    def sources(self) -> list[dict[str, Any]]:
        sources: list[dict[str, Any]] = self.as_dict.get("sources", [])
        return sources

    @property
    def hashes(self) -> list[dict[str, Any]]:
        hashes: list[dict[str, Any]] = self.as_dict.get("hashes", [])
        return hashes

    @property
    def created_from_basename(self) -> str | None:
        return self.as_dict.get("created_from_basename")

    @property
    def extra_files(self) -> str | None:
        return self.as_dict.get("extra_files")

    @property
    def effective_state(self) -> str:
        return self.as_dict.get("state") or "ok"

    @property
    def row(self) -> Any:
        return self.as_dict.get("row") or None


class RegexCollectedDatasetMatch(JsonCollectedDatasetMatch):
    def __init__(
        self, re_match: re.Match[str], collector: CollectorT | None, filename: str, path: str | None = None
    ) -> None:
        super().__init__(re_match.groupdict(), collector, filename, path=path)


class DiscoveredResultState(NamedTuple):
    info: str | None
    state: str


class DiscoveredFile(NamedTuple):
    path: str
    collector: CollectorT | None
    match: JsonCollectedDatasetMatch

    def discovered_state(self, element: dict[str, Any], final_job_state: str = "ok") -> DiscoveredResultState:
        info = element.get("info", None)
        return DiscoveredResultState(info, final_job_state)


class DiscoveredDeferredFile(NamedTuple):
    collector: CollectorT | None
    match: JsonCollectedDatasetMatch

    def discovered_state(self, element: dict[str, Any], final_job_state: str = "ok") -> DiscoveredResultState:
        info = element.get("info", None)
        state = "deferred" if final_job_state == "ok" else final_job_state
        return DiscoveredResultState(info, state)

    @property
    def path(self) -> None:
        return None


class DiscoveredFileError(NamedTuple):
    error_message: str
    collector: CollectorT | None
    match: JsonCollectedDatasetMatch
    path: str | None = None

    def discovered_state(self, element: dict[str, Any], final_job_state: str = "ok") -> DiscoveredResultState:
        info = self.error_message
        return DiscoveredResultState(info, "error")


DiscoveredResult = DiscoveredFile | DiscoveredDeferredFile | DiscoveredFileError


def discover_target_directory(dir_name: str | None, job_working_directory: StrPath) -> StrPath:
    if dir_name:
        return safe_path_from_directory(dir_name, job_working_directory)
    else:
        return job_working_directory


def discover_files(
    output_name: str,
    tool_provided_metadata: BaseToolProvidedMetadata,
    extra_file_collectors: Sequence[CollectorT],
    job_working_directory: StrPath,
    matchable: HasId | None,
) -> Iterator[DiscoveredFile]:
    if extra_file_collectors and extra_file_collectors[0].discover_via == "tool_provided_metadata":
        # just load entries from tool provided metadata...
        assert len(extra_file_collectors) == 1
        extra_file_collector = extra_file_collectors[0]
        target_directory = discover_target_directory(extra_file_collector.directory, job_working_directory)
        for dataset in tool_provided_metadata.get_new_datasets(output_name):
            filename = dataset["filename"]
            path = safe_path_from_directory(filename, target_directory)
            yield DiscoveredFile(
                path,
                extra_file_collector,
                JsonCollectedDatasetMatch(dataset, extra_file_collector, filename, path=path),
            )
    else:
        for match, collector in walk_over_file_collectors(extra_file_collectors, job_working_directory, matchable):
            assert match.path is not None
            yield DiscoveredFile(match.path, collector, match)


def walk_over_file_collectors(
    extra_file_collectors: Sequence[CollectorT], job_working_directory: StrPath, matchable: HasId | None
) -> Iterator[tuple[RegexCollectedDatasetMatch, DatasetCollector]]:
    for extra_file_collector in extra_file_collectors:
        assert isinstance(extra_file_collector, DatasetCollector) and extra_file_collector.discover_via == "pattern"
        for match in walk_over_extra_files(
            extra_file_collector.directory, extra_file_collector, job_working_directory, matchable
        ):
            yield match, extra_file_collector


def walk_over_extra_files(
    target_dir: str | None,
    extra_file_collector: DatasetCollector,
    job_working_directory: StrPath,
    matchable: HasId | None,
    parent_paths: list[str] | None = None,
) -> Iterator[RegexCollectedDatasetMatch]:
    """
    Walks through all files in a given directory, and returns all files that
    match the given collector's match criteria. If the collector has the
    recurse flag enabled, will also recursively descend into child folders.
    """
    parent_paths = parent_paths or []

    def _walk(
        target_dir: str | None,
        extra_file_collector: DatasetCollector,
        job_working_directory: StrPath,
        matchable: HasId | None,
        parent_paths: list[str],
    ) -> Iterator[RegexCollectedDatasetMatch]:
        directory = discover_target_directory(target_dir, job_working_directory)
        if os.path.isdir(directory):
            for filename in os.listdir(directory):
                path = os.path.join(directory, filename)
                if os.path.isdir(path):
                    if extra_file_collector.recurse:
                        new_parent_paths = parent_paths[:]
                        new_parent_paths.append(filename)
                        # The current directory is already validated, so use that as the next job_working_directory when recursing
                        yield from _walk(
                            filename, extra_file_collector, directory, matchable, parent_paths=new_parent_paths
                        )
                else:
                    match = extra_file_collector.match(matchable, filename, path=path, parent_paths=parent_paths)
                    if match:
                        # A matched path is part of the declared output. Reject an
                        # escaping symlink instead of silently producing an incomplete
                        # collection whose missing element is difficult to diagnose.
                        ensure_path_in_directory(path, directory)
                        yield match

    yield from extra_file_collector.sort(
        _walk(target_dir, extra_file_collector, job_working_directory, matchable, parent_paths)
    )
