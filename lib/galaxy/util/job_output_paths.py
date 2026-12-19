"""Checks that the files a job's outputs are collected from stay where the job may write, and on their names.

They live outside :mod:`galaxy.model` so the metadata process can apply them without
importing the model.
"""

import os
from pathlib import Path

from galaxy.util import (
    in_directory,
    StrPath,
)

# The length of the name columns of the associations between a job and its inputs and outputs.
JOB_IO_NAME_MAX_LENGTH = 255


class JobOutputNameTooLongError(ValueError):
    pass


def check_job_io_name_length(name: str) -> None:
    """Raise :class:`JobOutputNameTooLongError` if ``name`` is too long for the name of a job input or output."""
    if name and len(name) > JOB_IO_NAME_MAX_LENGTH:
        raise JobOutputNameTooLongError(
            f"Tool produced an output name that exceeds the {JOB_IO_NAME_MAX_LENGTH} character name length limit "
            f"(got {len(name)} characters), tool is likely broken"
        )


class OutputCollectionSecurityError(ValueError):
    """Raised when job-provided output metadata crosses a collection trust boundary."""


class InvalidDiscoveredFilePathError(OutputCollectionSecurityError):
    def __init__(self) -> None:
        super().__init__("Job output refers to a file outside its allowed working directory.")


class UntrustedToolProvidedMetadataError(OutputCollectionSecurityError):
    def __init__(self) -> None:
        super().__init__("This tool is not permitted to create unnamed outputs.")


class ExternalOutputPathNotAllowedError(OutputCollectionSecurityError):
    def __init__(self) -> None:
        super().__init__("This tool is not permitted to collect output files from outside its working directory.")


def ensure_path_in_directory(path: StrPath, directory: StrPath) -> StrPath:
    if not in_directory(path, directory):
        raise InvalidDiscoveredFilePathError()
    return path


def safe_path_from_directory(path: StrPath, directory: StrPath) -> str:
    joined = os.path.join(directory, path)
    ensure_path_in_directory(joined, directory)
    return joined


def ensure_job_path_in_job_directory(path: StrPath, job_directory: StrPath) -> None:
    """Reject ``path`` if it is located in ``job_directory`` but resolves to a location outside of it.

    Paths located elsewhere, e.g. object store paths of outputs written there directly, are not checked.
    Symbolic links above ``job_directory`` are trusted, links below it are not.
    """
    real_job_directory = os.path.realpath(job_directory)
    absolute_path = Path(os.path.abspath(path))
    if os.path.lexists(absolute_path) and any(
        os.path.realpath(parent) == real_job_directory for parent in absolute_path.parents
    ):
        ensure_path_in_directory(absolute_path, real_job_directory)
