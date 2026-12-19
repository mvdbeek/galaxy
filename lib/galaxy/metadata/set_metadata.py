"""
Execute an external process to set_meta() on a provided list of pickled datasets.

This was formerly scripts/set_metadata.py and expects these arguments:

    %prog datatypes_conf.xml job_metadata_file metadata_kwds,metadata_out,metadata_results_code,output_filename_override,metadata_override... max_metadata_value_size

Galaxy should be importable on sys.path and output_filename_override should be
set to the path of the dataset on which metadata is being set
(output_filename_override could previously be left empty and the path would be
constructed automatically).
"""

import glob
import json
import logging
import os
import sys
import traceback
from collections.abc import Iterator
from dataclasses import (
    dataclass,
    field,
)
from functools import partial
from pathlib import Path
from typing import (
    Any,
    Protocol,
)

try:
    from pulsar.client.staging import COMMAND_VERSION_FILENAME
except ImportError:
    # Package unit tests
    COMMAND_VERSION_FILENAME = "COMMAND_VERSION"

import galaxy.datatypes.registry
import galaxy.model.mapping
from galaxy.datatypes import sniff
from galaxy.datatypes.data import (
    Directory,
    validate,
)
from galaxy.datatypes.metadata import (
    FileParameter,
    MetadataTempFile,
)
from galaxy.exceptions import MessageException
from galaxy.job_execution.compute_environment import dataset_path_to_extra_path
from galaxy.job_execution.dataset_discovery import MaxDiscoveredFilesExceededError
from galaxy.job_execution.output_collect import (
    BaseJobContext,
    collect_dynamic_outputs,
    collect_primary_datasets,
    validate_unnamed_outputs,
)
from galaxy.job_execution.output_files import (
    collect_extra_files,
    collect_shrinked_content_from_path,
    default_exit_code_file,
    read_exit_code_from,
    TOOL_PROVIDED_JOB_METADATA_KEYS,
)
from galaxy.metadata import job_metadata_directory
from galaxy.metadata.output_datasets import (
    load_input_datasets,
    load_output_collections,
    load_output_datasets,
    OutputCollection,
    OutputDataset,
    OutputHistoryCollection,
    OutputJob,
    OutputsExportStore,
    OutputsJobContext,
    UnsupportedOutputError,
)
from galaxy.metadata.sessionless_job_context import SessionlessJobContext
from galaxy.model import (
    Dataset,
    DatasetInstance,
    HistoryDatasetAssociation,
    Job,
    store,
)
from galaxy.model.store import SessionlessContext
from galaxy.objectstore import (
    BaseObjectStore,
    build_object_store_from_config,
    ObjectStore,
)
from galaxy.schema.states import JobState
from galaxy.tool_util.output_checker import (
    AnyJobMessage,
    check_output,
    DETECTED_JOB_STATE,
    MaxDiscoveredFilesJobMessage,
    output_discovery_job_message,
    OutputCollectionSecurityJobMessage,
    runtime_environment_job_messages,
)
from galaxy.tool_util.parser.output_collection_def import DEFAULT_EXTRA_FILENAME_PATTERN
from galaxy.tool_util.parser.stdio import (
    StdioErrorLevel,
    ToolStdioExitCode,
    ToolStdioRegex,
)
from galaxy.tool_util.provided_metadata import (
    BaseToolProvidedMetadata,
    NullToolProvidedMetadata,
    parse_tool_provided_metadata,
)
from galaxy.util import (
    safe_contains,
    stringify_dictionary_keys,
    StrPath,
    total_size,
    unicodify,
)
from galaxy.util.expressions import ExpressionContext
from galaxy.util.job_output_paths import (
    ensure_job_path_in_job_directory,
    ensure_path_in_directory,
    JobOutputNameTooLongError,
    OutputCollectionSecurityError,
)
from galaxy.util.model_store_directory import (
    ATTRS_FILENAME_COLLECTIONS,
    ATTRS_FILENAME_DATASETS,
    ATTRS_FILENAME_JOBS,
    ModelStoreDirectory,
)

logging.basicConfig()
log = logging.getLogger(__name__)


MAX_STDIO_READ_BYTES = 100 * 10**6  # 100 MB


def reset_external_filename(dataset_instance: DatasetInstance):
    assert dataset_instance.dataset
    dataset_instance.dataset.external_filename = None
    dataset_instance.dataset.extra_files_path = None


def push_if_necessary(object_store: ObjectStore, dataset: DatasetInstance, external_filename):
    # Here we might be updating a disk based objectstore when outputs_to_working_directory is used,
    # or a remote object store from its cache path.
    # empty files could happen when outputs are discovered from working dir,
    # empty file check needed for e.g. test/integration/test_extended_metadata_outputs_to_working_directory.py::test_tools[multi_output_assign_primary]
    assert dataset.dataset is not None
    if not dataset.dataset.purged and os.path.getsize(external_filename):
        object_store.update_from_file(dataset.dataset, file_name=external_filename, create=True)


def set_validated_state(dataset_instance):
    datatype_validation = validate(dataset_instance)

    dataset_instance.validated_state = datatype_validation.state
    dataset_instance.validated_state_message = datatype_validation.message

    # Set special metadata property that will reload this on server side.
    dataset_instance.metadata.__validated_state__ = datatype_validation.state
    dataset_instance.metadata.__validated_state_message__ = datatype_validation.message


def set_meta_with_tool_provided(
    dataset_instance,
    file_dict,
    set_meta_kwds,
    datatypes_registry,
    max_metadata_value_size,
    groom_directory_content=True,
):
    # This method is somewhat odd, in that we set the metadata attributes from tool,
    # then call set_meta, then set metadata attributes from tool again.
    # This is intentional due to interplay of overwrite kwd, the fact that some metadata
    # parameters may rely on the values of others, and that we are accepting the
    # values provided by the tool as Truth.
    if (extension := dataset_instance.extension) == "_sniff_":
        try:
            extension = sniff.handle_uploaded_dataset_file(dataset_instance.dataset.get_file_name(), datatypes_registry)
            # We need to both set the extension so it is available to set_meta
            # and record it in the metadata so it can be reloaded on the server
            # side and the model updated (see MetadataCollection.{from,to}_JSON_dict)
            dataset_instance.extension = extension
            # Set special metadata property that will reload this on server side.
            dataset_instance.metadata.__extension__ = extension
        except Exception:
            log.exception("Problem sniffing datatype.")

    for metadata_name, metadata_value in file_dict.get("metadata", {}).items():
        setattr(dataset_instance.metadata, metadata_name, metadata_value)
    if not dataset_instance.metadata_deferred:
        datatype = dataset_instance.datatype
        if groom_directory_content and isinstance(datatype, Directory):
            # Settle the directory layout of a new dataset before metadata is read from it.
            datatype.groom_directory_content(dataset_instance.extra_files_path)
        datatype.set_meta(dataset_instance, **set_meta_kwds)
    for metadata_name, metadata_value in file_dict.get("metadata", {}).items():
        setattr(dataset_instance.metadata, metadata_name, metadata_value)

    if max_metadata_value_size:
        for k, v in list(dataset_instance.metadata.items()):
            if total_size(v) > max_metadata_value_size:
                log.info(f"Key {k} too large for metadata, discarding")
                dataset_instance.metadata.remove_key(k)


def set_metadata():
    set_metadata_portable()


def get_metadata_params(tool_job_working_directory):
    metadata_params_path = os.path.join(tool_job_working_directory, "metadata", "params.json")
    try:
        with open(metadata_params_path) as f:
            return json.load(f)
    except OSError:
        raise Exception(f"Failed to find metadata/params.json from cwd [{tool_job_working_directory}]")


def build_object_store(tool_job_working_directory) -> BaseObjectStore:
    object_store_conf_path = os.path.join(tool_job_working_directory, "metadata", "object_store_conf.json")
    with open(object_store_conf_path) as f:
        config_dict = json.load(f)
    assert config_dict is not None
    # build an object store but disable any process management associated with it
    # we're using it as a library - not as a service.
    return build_object_store_from_config(None, config_dict=config_dict, disable_process_management=True)


def get_object_store(tool_job_working_directory, object_store=None):
    if not object_store:
        object_store = build_object_store(tool_job_working_directory)
    Dataset.object_store = object_store
    return object_store


def resolve_output_path(
    dataset,
    external_filename: str,
    dataset_filename_override: str,
    dataset_filename_fallback: str | None,
    tool_job_working_directory: Path,
) -> str:
    """Return the path of the file the job wrote for ``dataset``.

    ``external_filename`` may be a glob pattern. An output the job did not write is marked purged.
    """
    if dataset_filename_fallback and not os.path.exists(external_filename):
        # Same as the from_work_dir copy in the job script: unless exactly
        # one file matches, keep what the tool wrote to the output path.
        matches = glob.glob(external_filename)
        if len(matches) != 1:
            if matches:
                log.warning(
                    "%s files matched by output glob '%s', using '%s'",
                    len(matches),
                    external_filename,
                    dataset_filename_fallback,
                )
            external_filename = dataset_filename_fallback
    if not os.path.exists(external_filename):
        matches = glob.glob(external_filename)
        if matches:
            assert len(matches) == 1, f"{len(matches)} file(s) matched by output glob '{external_filename}'"
            external_filename = matches[0]
            assert safe_contains(
                tool_job_working_directory, external_filename
            ), f"Cannot collect output '{external_filename}' from outside of working directory"
            created_from_basename = os.path.relpath(
                external_filename, os.path.join(tool_job_working_directory, "working")
            )
            dataset.dataset.created_from_basename = created_from_basename
        elif os.path.exists(dataset_path_to_extra_path(external_filename)):
            # Only output is extra files dir, but no primary output file, that's fine,
            # but make sure we create an empty primary output file. It's a little
            # weird to do this, but it does indicate that there's nothing wrong with the file,
            # as opposed to perhaps a storage issue.
            with open(external_filename, "wb"):
                pass
        elif not os.path.exists(dataset_filename_override):
            # purged output ?
            dataset.purged = True
            dataset.dataset.purged = True
            # Galaxy doesn't import purged from this export, it keeps its own flag.
            # Without a final state an output that is really missing would stay queued.
            dataset.state = dataset.dataset.state = dataset.states.ERROR
        else:
            raise Exception(f"Output file '{external_filename}' not found")
    return external_filename


def set_output_paths(
    dataset,
    external_filename: str,
    dataset_filename_override: str,
    tool_job_working_directory: Path,
    object_store: ObjectStore | None,
) -> str | None:
    """Point ``dataset`` at the file and the extra files the job wrote.

    Return the name of the extra files directory in the job directory, if the job wrote one.
    """
    # Only set external filename if we're dealing with files in job working directory.
    # Fixes link_data_only uploads
    dataset.dataset.external_filename = external_filename
    # We derive extra_files_dir_name from external_filename, because OutputsToWorkingDirectoryPathRewriter
    # always rewrites the path to include the uuid, even if store_by is set to id, and the extra files
    # rewrite is derived from the dataset path (since https://github.com/galaxyproject/galaxy/pull/16541).
    extra_files_dir_name = os.path.basename(dataset_path_to_extra_path(external_filename))
    # TODO: all extra file outputs should be stored in outputs, but keep fallback for running jobs. Remove in 23.2.
    for output_location in ("outputs", "working"):
        files_path = os.path.abspath(os.path.join(tool_job_working_directory, output_location, extra_files_dir_name))
        if os.path.exists(files_path):
            dataset.dataset.external_extra_files_path = files_path
            return extra_files_dir_name
    # extra files dir didn't exist in working or outputs directory
    if dataset_filename_override and not object_store:
        # not extended metadata (so no object store) and outputs_to_working_directory off
        dataset.dataset.external_extra_files_path = os.path.join(
            os.path.dirname(dataset_filename_override), extra_files_dir_name
        )
    return None


def load_output_metadata(
    dataset, output_name: str, override_metadata_path: StrPath, tool_provided_metadata: BaseToolProvidedMetadata
) -> dict[str, Any]:
    """Apply the extension and the metadata files the job provided for ``dataset``.

    Return the metadata the tool provided for the output.
    """
    file_dict = tool_provided_metadata.get_dataset_meta(output_name, dataset.dataset.id, dataset.dataset.uuid)
    if "ext" in file_dict:
        dataset.extension = file_dict["ext"]
    # Metadata FileParameter types may not be writable on a cluster node, and are therefore temporarily substituted with MetadataTempFiles
    with open(override_metadata_path) as f:
        override_metadata = json.load(f)
    for metadata_name, metadata_file_override in override_metadata:
        if MetadataTempFile.is_JSONified_value(metadata_file_override):
            metadata_file_override = MetadataTempFile.from_JSON(metadata_file_override)
        setattr(dataset.metadata, metadata_name, metadata_file_override)
    return file_dict


class ToolStreamsNotFoundError(Exception):
    """The job directory has no standard output and error of the tool, so metadata cannot be collected."""


def read_tool_streams(tool_job_working_directory: Path, is_celery_task: bool) -> tuple[str, str]:
    """Return the standard output and error of the tool the job ran."""
    working_directory = os.fspath(tool_job_working_directory)
    outputs_directory = os.path.join(working_directory, "outputs")
    if not os.path.exists(outputs_directory):
        outputs_directory = working_directory
    metadata_directory = os.path.join(working_directory, "metadata")

    # TODO: constants...
    locations = [
        (metadata_directory, "tool_"),
        (outputs_directory, "tool_"),
        (working_directory, ""),
    ]
    for directory, prefix in locations:
        if directory and os.path.exists(os.path.join(directory, f"{prefix}stdout")):
            with open(os.path.join(directory, f"{prefix}stdout"), "rb") as f:
                tool_stdout = unicodify(f.read(MAX_STDIO_READ_BYTES), strip_null=True)
            with open(os.path.join(directory, f"{prefix}stderr"), "rb") as f:
                tool_stderr = unicodify(f.read(MAX_STDIO_READ_BYTES), strip_null=True)
            break
    else:
        if os.path.exists(os.path.join(tool_job_working_directory, "task_0")):
            # We have a task splitting job
            tool_stdout = ""
            tool_stderr = ""
            paths = tool_job_working_directory.glob("task_*")
            for path in paths:
                with open(path / "outputs" / "tool_stdout", "rb") as f:
                    task_stdout = unicodify(f.read(MAX_STDIO_READ_BYTES), strip_null=True)
                    if task_stdout:
                        tool_stdout = f"{tool_stdout}[{path.name} stdout]\n{task_stdout}\n"
                with open(path / "outputs" / "tool_stderr", "rb") as f:
                    task_stderr = unicodify(f.read(MAX_STDIO_READ_BYTES), strip_null=True)
                    if task_stderr:
                        tool_stderr = f"{tool_stderr}[{path.name} stderr]\n{task_stderr}\n"
        else:
            wdc = os.listdir(tool_job_working_directory)
            odc = os.listdir(outputs_directory)
            if not is_celery_task:
                error_desc = "Failed to find tool_stdout or tool_stderr for this job, cannot collect metadata"
                error_extra = f"Working dir contents [{wdc}], output directory contents [{odc}]"
                log.warning(f"{error_desc}. {error_extra}")
                raise ToolStreamsNotFoundError(error_desc)
            else:
                tool_stdout = tool_stderr = ""
    return tool_stdout, tool_stderr


def check_job_output(
    tool_job_working_directory: Path,
    metadata_params: dict[str, Any],
    tool_provided_metadata: BaseToolProvidedMetadata,
    tool_stdout: str,
    tool_stderr: str,
) -> tuple[JobState, str, str, list[AnyJobMessage]]:
    """Check the tool's exit code and streams.

    Return the final job state, the streams as the job reports them, and the job messages.
    """
    tool_dict = metadata_params["tool"]
    stdio_exit_code_dicts, stdio_regex_dicts = tool_dict["stdio_exit_codes"], tool_dict["stdio_regexes"]
    stdio_exit_codes = list(map(ToolStdioExitCode, stdio_exit_code_dicts))
    stdio_regexes = list(map(ToolStdioRegex, stdio_regex_dicts))
    job_id_tag = metadata_params["job_id_tag"]

    # The current directory is not the job directory when this runs as a Celery task.
    exit_code_file = default_exit_code_file(tool_job_working_directory, job_id_tag)
    tool_exit_code = read_exit_code_from(exit_code_file, job_id_tag)

    check_output_detected_state, tool_stdout, tool_stderr, job_messages = check_output(
        stdio_regexes, stdio_exit_codes, tool_stdout, tool_stderr, tool_exit_code
    )
    job_messages.extend(
        runtime_environment_job_messages(
            str(tool_job_working_directory), tool_dict.get("required_runtime_environment_variables", [])
        )
    )
    if check_output_detected_state == DETECTED_JOB_STATE.OK and not tool_provided_metadata.has_failed_outputs():
        final_job_state = JobState.OK
    else:
        final_job_state = JobState.ERROR
    return final_job_state, tool_stdout, tool_stderr, job_messages


def read_version_string(tool_job_working_directory: Path, metadata_params: dict[str, Any]) -> str | None:
    default_version_string_path = os.path.join("outputs", COMMAND_VERSION_FILENAME)
    version_string_path = tool_job_working_directory / metadata_params.get(
        "compute_version_path", default_version_string_path
    )
    return collect_shrinked_content_from_path(version_string_path)


def read_command_line(tool_script_file: Path) -> str | None:
    """Return the command line of the tool, without the command that reports its version."""
    if not os.path.exists(tool_script_file):
        return None
    with open(tool_script_file) as command_fh:
        command_line_lines = []
        for i, line in enumerate(command_fh):
            if i == 0 and line.endswith("COMMAND_VERSION 2>&1;"):
                # Don't record version command as part of command line
                continue
            command_line_lines.append(line)
        return "".join(command_line_lines).strip()


class OutputExportStore(Protocol):
    def add_dataset(self, dataset) -> None: ...


@dataclass
class JobOutputsContext:
    """What setting the metadata of a job's outputs needs to know about the job."""

    tool_job_working_directory: Path
    metadata_params: dict[str, Any]
    tool_provided_metadata: BaseToolProvidedMetadata
    datatypes_registry: galaxy.datatypes.registry.Registry
    metadata_tmp_files_dir: str
    extended_metadata_collection: bool
    object_store: ObjectStore | None = None
    export_store: OutputExportStore | None = None
    final_job_state: JobState = JobState.OK
    expression_context: ExpressionContext | None = None
    version_string: str | None = None
    # The datasets that the tool provided metadata names as unnamed outputs, by dataset id.
    unnamed_id_to_path: dict[int, str] = field(default_factory=dict)
    unnamed_is_deferred: dict[int, bool] = field(default_factory=dict)
    output_collection_security_error: OutputCollectionSecurityError | None = None
    # The streams of the tool and the messages, as the job reports them.
    tool_stdout: str = ""
    tool_stderr: str = ""
    job_messages: list[AnyJobMessage] = field(default_factory=list)

    def check_job_output(self, is_celery_task: bool) -> None:
        """Read the tool's streams, exit code and version, and decide the state of the job from them."""
        tool_stdout, tool_stderr = read_tool_streams(self.tool_job_working_directory, is_celery_task)
        self.final_job_state, self.tool_stdout, self.tool_stderr, self.job_messages = check_job_output(
            self.tool_job_working_directory, self.metadata_params, self.tool_provided_metadata, tool_stdout, tool_stderr
        )
        self.version_string = read_version_string(self.tool_job_working_directory, self.metadata_params)
        self.expression_context = ExpressionContext(dict(stdout=self.tool_stdout[:255], stderr=self.tool_stderr[:255]))

    def finish_job(self, job: "Job | OutputJob") -> None:
        """Set the streams, messages, state and command line of the job."""
        job.set_streams(tool_stdout=self.tool_stdout, tool_stderr=self.tool_stderr, job_messages=self.job_messages)
        job.state = self.final_job_state
        if (command_line := read_command_line(self.tool_job_working_directory / "tool_script.sh")) is not None:
            job.command_line = command_line

    def discover_outputs(
        self,
        job_context: BaseJobContext,
        output_instances: dict[str, Any],
        output_collections: dict[str, Any],
        job: "Job | OutputJob | None",
    ) -> bool:
        """Discover the datasets and collection elements of the outputs with ``job_context``.

        Return whether discovering them failed, which fails the job.
        """
        input_ext = json.loads(self.metadata_params["job_params"].get("__input_ext") or '"data"')
        try:
            if self.output_collection_security_error:
                raise self.output_collection_security_error
            collect_primary_datasets(
                job_context,
                output_instances,
                input_ext=input_ext,
            )
            collect_dynamic_outputs(job_context, output_collections)
        except (MaxDiscoveredFilesExceededError, JobOutputNameTooLongError, OutputCollectionSecurityError) as e:
            log.warning("Job failed during extended metadata output discovery: %s", e)
            self.final_job_state = JobState.ERROR
            message: AnyJobMessage
            if isinstance(e, OutputCollectionSecurityError):
                message = OutputCollectionSecurityJobMessage(
                    type="output_collection_security",
                    desc=str(e),
                    code_desc=None,
                    error_level=StdioErrorLevel.FATAL,
                )
            else:
                message = MaxDiscoveredFilesJobMessage(
                    type="max_discovered_files",
                    desc=str(e),
                    code_desc=None,
                    error_level=StdioErrorLevel.FATAL,
                )
            self.job_messages.append(message)
            return True
        except MessageException as e:
            log.warning("Job failed during extended metadata output discovery: %s", e)
            self.final_job_state = JobState.ERROR
            self.job_messages.append(output_discovery_job_message(unicodify(e)))
            return True
        except Exception:
            log.exception("Unexpected failure during extended metadata output discovery")
            self.final_job_state = JobState.ERROR
            if job:
                job.traceback = unicodify(traceback.format_exc(), strip_null=True)
            self.job_messages.append(output_discovery_job_message())
            return True
        return False

    def record_unnamed_outputs(self, unnamed_outputs: list[dict[str, Any]], job_working_directory: StrPath) -> None:
        """Record where the files of the datasets the job lists in its galaxy.json are, or that they are deferred."""
        for unnamed_output_dict in unnamed_outputs:
            destination = unnamed_output_dict["destination"]
            elements = unnamed_output_dict["elements"]
            destination_type = destination["type"]
            if destination_type == "hdas":
                for element in elements:
                    object_id = element.get("object_id")
                    if element.get("state") == "deferred":
                        self.unnamed_is_deferred[object_id] = True
                        continue
                    filename = element.get("filename")
                    if filename and object_id:
                        self.unnamed_id_to_path[object_id] = os.path.join(job_working_directory, filename)

    def set_meta(self, dataset_instance, file_dict, set_meta_kwds, groom_directory_content=True) -> None:
        if not self.extended_metadata_collection:
            set_meta_kwds["metadata_tmp_files_dir"] = self.metadata_tmp_files_dir
        set_meta_with_tool_provided(
            dataset_instance,
            file_dict,
            set_meta_kwds,
            self.datatypes_registry,
            self.metadata_params.get("max_metadata_value_size") or 0,
            groom_directory_content=groom_directory_content,
        )


def set_output_metadata(
    context: JobOutputsContext, output_name: str, output_dict: dict[str, Any], dataset
) -> dict[str, Any]:
    """Set the metadata of the output ``output_name``, and record whether that succeeded.

    Return the keyword arguments for the datatype's ``set_meta``.
    """
    tool_job_working_directory = context.tool_job_working_directory
    metadata_params = context.metadata_params
    tool_provided_metadata = context.tool_provided_metadata
    object_store = context.object_store
    export_store = context.export_store
    final_job_state = context.final_job_state
    unnamed_id_to_path = context.unnamed_id_to_path
    output_collection_security_error = context.output_collection_security_error
    dataset_instance_id = output_dict["id"]

    filename_kwds = tool_job_working_directory / f"metadata/metadata_kwds_{output_name}"
    filename_out = tool_job_working_directory / f"metadata/metadata_out_{output_name}"
    filename_results_code = tool_job_working_directory / f"metadata/metadata_results_{output_name}"
    override_metadata = tool_job_working_directory / f"metadata/metadata_override_{output_name}"
    dataset_filename_override = output_dict["filename_override"]
    dataset_filename_fallback = output_dict.get("filename_fallback")
    # Params written before this key existed are for job outputs, which are groomed.
    groom_directory_content = output_dict.get("groom_directory_content", True)
    # Same block as below...
    set_meta_kwds = stringify_dictionary_keys(
        json.load(open(filename_kwds))
    )  # load kwds; need to ensure our keywords are not unicode
    object_store_update_actions = []
    job_extra_files_dir_name: str | None = None
    try:
        if output_collection_security_error:
            raise output_collection_security_error
        is_deferred = bool(context.unnamed_is_deferred.get(dataset_instance_id))
        dataset.metadata_deferred = is_deferred
        if not is_deferred:
            external_filename = resolve_output_path(
                dataset,
                unnamed_id_to_path.get(dataset_instance_id, dataset_filename_override),
                dataset_filename_override,
                dataset_filename_fallback,
                tool_job_working_directory,
            )
            # override filename if we're dealing with outputs to working directory and dataset is not linked to
            link_data_only = metadata_params.get("link_data_only")
            if not link_data_only:
                job_extra_files_dir_name = set_output_paths(
                    dataset, external_filename, dataset_filename_override, tool_job_working_directory, object_store
                )
        file_dict = load_output_metadata(dataset, output_name, override_metadata, tool_provided_metadata)
        if output_dict.get("validate", False):
            set_validated_state(dataset)

        if context.extended_metadata_collection:
            if not object_store or not export_store:
                # Can't happen, but type system doesn't know
                raise Exception("object_store not built")
            if not is_deferred and not link_data_only:
                if dataset_instance_id not in unnamed_id_to_path:
                    object_store_update_actions.append(
                        partial(push_if_necessary, object_store, dataset, external_filename)
                    )
                object_store_update_actions.append(partial(reset_external_filename, dataset))
            object_store_update_actions.append(partial(dataset.set_total_size))
            object_store_update_actions.append(partial(export_store.add_dataset, dataset))
            if dataset_instance_id not in unnamed_id_to_path and not dataset.dataset.purged:
                object_store_update_actions.append(
                    partial(
                        collect_extra_files,
                        object_store,
                        dataset,
                        str(tool_job_working_directory),
                        extra_files_dir_name=job_extra_files_dir_name,
                    )
                )
                dataset_state = "deferred" if (is_deferred and final_job_state == "ok") else final_job_state
                if not dataset.state == dataset.states.ERROR:
                    # Don't overwrite failed state (for invalid content) here
                    dataset.state = dataset.dataset.state = dataset_state
                # We're going to run through set_metadata in collect_dynamic_outputs with more contextual metadata,
                # so only run set_meta for fixed outputs
                if not dataset.dataset.purged:
                    context.set_meta(dataset, file_dict, set_meta_kwds, groom_directory_content)
            # TODO: merge expression_context into tool_provided_metadata so we don't have to special case this (here and in _finish_dataset)
            meta = tool_provided_metadata.get_dataset_meta(output_name, dataset.dataset.id, dataset.dataset.uuid)
            expression_context: ExpressionContext | None
            if meta:
                expression_context = ExpressionContext(meta, context.expression_context)
            else:
                expression_context = context.expression_context
            assert expression_context is not None
            dataset.blurb = "done"
            dataset.peek = "no peek"
            dataset.info = dataset.info or ""
            # Discovered datasets (as fetched by data fetch) keep their own info, not the job's output.
            if not getattr(dataset, "discovered", False):
                if expression_context["stdout"].strip():
                    # Ensure white space between entries
                    dataset.info = f"{dataset.info.rstrip()}\n{expression_context['stdout'].strip()}"
                if expression_context["stderr"].strip():
                    # Ensure white space between entries
                    dataset.info = f"{dataset.info.rstrip()}\n{expression_context['stderr'].strip()}"
            dataset.tool_version = context.version_string
            if not final_job_state == JobState.ERROR:
                line_count = expression_context.get("line_count", None)
                dataset.set_peek(line_count=line_count)
            for context_key in TOOL_PROVIDED_JOB_METADATA_KEYS:
                if context_key in expression_context:
                    context_value = expression_context[context_key]
                    setattr(dataset, context_key, context_value)
        else:
            if dataset_instance_id not in unnamed_id_to_path and not dataset.dataset.purged:
                # We're going to run through set_metadata in collect_dynamic_outputs with more contextual metadata,
                # so only run set_meta for fixed outputs
                context.set_meta(dataset, file_dict, set_meta_kwds, groom_directory_content)
            dataset.metadata.to_JSON_dict(filename_out)  # write out results of set_meta

        with open(filename_results_code, "w+") as tf:
            json.dump((True, "Metadata has been set successfully"), tf)  # setting metadata has succeeded
    except Exception:
        with open(filename_results_code, "w+") as tf:
            json.dump((False, traceback.format_exc()), tf)  # setting metadata has failed somehow
        if export_store and not object_store_update_actions and not output_collection_security_error:
            # The output was not collected, export it in error state so it isn't left queued.
            # A rejected output is not exported: the job is exported in error state with the
            # security message, and Galaxy fails the job's outputs.
            dataset.state = dataset.dataset.state = dataset.states.ERROR
            if not metadata_params.get("link_data_only"):
                object_store_update_actions.append(partial(reset_external_filename, dataset))
            object_store_update_actions.append(partial(dataset.set_total_size))
            object_store_update_actions.append(partial(export_store.add_dataset, dataset))
    finally:
        for action in object_store_update_actions:
            action()
    return set_meta_kwds


def set_metadata_portable(
    tool_job_working_directory=None,
    object_store: ObjectStore | None = None,
    extended_metadata_collection: bool | None = None,
):
    is_celery_task = tool_job_working_directory is not None
    tool_job_working_directory = Path(tool_job_working_directory or os.path.abspath(os.getcwd()))
    metadata_tmp_files_dir = job_metadata_directory(tool_job_working_directory)
    metadata_params = get_metadata_params(tool_job_working_directory)
    if not is_celery_task:
        if not extended_metadata_collection:
            # Legacy handling for datatypes that don't pass metadata_tmp_files_dir from set_meta kwargs
            # to MetadataTempFile constructor. Remove if we ever remove TS datatypes.
            MetadataTempFile.tmp_dir = metadata_tmp_files_dir
    datatypes_config = tool_job_working_directory / metadata_params["datatypes_config"]
    datatypes_registry = validate_and_load_datatypes_config(datatypes_config)
    max_discovered_files = metadata_params.get("max_discovered_files")
    outputs = metadata_params["outputs"]
    tool_provided_metadata = load_tool_provided_metadata(tool_job_working_directory, metadata_params)

    try:
        object_store = get_object_store(
            tool_job_working_directory=tool_job_working_directory, object_store=object_store
        )
    except (FileNotFoundError, AssertionError):
        object_store = None
    if extended_metadata_collection is None:
        extended_metadata_collection = bool(object_store)
    context = JobOutputsContext(
        tool_job_working_directory=tool_job_working_directory,
        metadata_params=metadata_params,
        tool_provided_metadata=tool_provided_metadata,
        datatypes_registry=datatypes_registry,
        metadata_tmp_files_dir=metadata_tmp_files_dir,
        extended_metadata_collection=extended_metadata_collection,
        object_store=object_store,
    )

    export_store = None
    discovery_failed = False
    if extended_metadata_collection:
        context.check_job_output(is_celery_task)
        # Load outputs.
        export_store = store.DirectoryModelExportStore(
            tool_job_working_directory / "metadata/outputs_populated",
            serialize_dataset_objects=True,
            for_edit=True,
            strip_metadata_files=False,
            serialize_jobs=True,
        )
        context.export_store = export_store
    import_model_store = store.imported_store_for_metadata(
        tool_job_working_directory / "metadata/outputs_new", object_store=object_store
    )
    assert isinstance(import_model_store.sa_session, SessionlessContext)

    job: Job | None = None
    if export_store:
        job = next(iter(import_model_store.sa_session.objects[Job].values()))

    job_context = SessionlessJobContext(
        metadata_params,
        tool_provided_metadata,
        object_store,
        export_store,
        import_model_store,
        tool_job_working_directory / "working",
        final_job_state=context.final_job_state,
        max_discovered_files=max_discovered_files,
        job=job,
    )

    try:
        unnamed_outputs = validate_unnamed_outputs(job_context)
        ensure_output_paths_in_job_directory(tool_job_working_directory, metadata_params)
    except OutputCollectionSecurityError as e:
        context.output_collection_security_error = e
        unnamed_outputs = []

    if extended_metadata_collection:
        if not export_store:
            # Can't happen, but type system doesn't know
            raise Exception("export_store not built")
        # discover extra outputs...
        output_collections = {}
        for name, output_collection in metadata_params["output_collections"].items():
            model_class = output_collection["model_class"]
            collection = import_model_store.sa_session.query(getattr(galaxy.model, model_class)).find(
                output_collection["id"]
            )
            output_collections[name] = collection
        output_instances = {}
        for name, output in metadata_params["outputs"].items():
            klass = getattr(galaxy.model, output.get("model_class", "HistoryDatasetAssociation"))
            output_instances[name] = import_model_store.sa_session.query(klass).find(output["id"])

        discovery_failed = context.discover_outputs(job_context, output_instances, output_collections, job)
        if job:
            context.finish_job(job)

    context.record_unnamed_outputs(unnamed_outputs, job_context.job_working_directory)

    set_meta_kwds = None
    for output_name, output_dict in outputs.items():
        klass = getattr(galaxy.model, output_dict.get("model_class", "HistoryDatasetAssociation"))
        dataset = import_model_store.sa_session.query(klass).find(output_dict["id"])
        assert dataset is not None
        set_meta_kwds = set_output_metadata(context, output_name, output_dict, dataset)

    if export_store:
        export_store.push_metadata_files()
        export_store._finalize()
        if discovery_failed and job:
            # _finalize() builds the jobs attrs file from included_datasets /
            # included_collections via `creating_job_associations`. For tools
            # whose only discoverable outputs are dynamic collections, nothing
            # reaches either of those before discovery fails, so _finalize()
            # writes an empty jobs list - and the ERROR state (plus
            # job_messages) we set on the job is not persisted. Export the job
            # once here so perform_import on the host side picks it up from
            # the jobs attrs file.
            export_store.export_job(job, include_job_data=False)
    if not extended_metadata_collection:
        # Galaxy discovers the galaxy.json datasets after the job and reads their metadata from the
        # rewritten galaxy.json. With extended metadata they were discovered above, and setting metadata
        # again on a placeholder dataset that is not in the object store fails for metadata files.
        # They are set with the set_meta keyword arguments of the last output.
        def set_meta(new_dataset_instance, file_dict):
            context.set_meta(new_dataset_instance, file_dict, set_meta_kwds)

        job_metadata = tool_job_working_directory / metadata_params["job_metadata"]
        write_job_metadata(tool_job_working_directory, job_metadata, set_meta, tool_provided_metadata)


def set_metadata_without_model() -> bool:
    """Set metadata on the outputs of a job without importing the model.

    The outputs are read from the attributes Galaxy exports for the metadata process, as
    :class:`~galaxy.metadata.output_datasets.OutputDataset` objects. Importing them into the
    model would import SQLAlchemy and map the whole schema, which costs more than setting
    the metadata of most outputs.

    Return ``False`` if the job needs the model, e.g. because it discovers outputs, or an
    output already has metadata files. :func:`set_metadata_portable` then sets metadata.

    In ``directory`` mode, also return ``False`` if setting metadata fails for any output, so
    that :func:`set_metadata_portable` sets metadata again and reports the failure as before.
    With extended metadata the outputs are moved into the object store while their metadata
    is set, so a failure from then on is reported as :func:`set_metadata_portable` reports it.
    """
    tool_job_working_directory = Path(os.path.abspath(os.getcwd()))
    try:
        job_outputs = load_job_outputs(tool_job_working_directory)
    except UnsupportedOutputError as e:
        log.debug("Setting metadata with the model: %s", e)
        return False
    except ToolStreamsNotFoundError:
        # set_metadata_portable fails the same way.
        raise
    except Exception:
        log.info("Loading the outputs without the model failed, setting metadata with the model", exc_info=True)
        return False
    if job_outputs.context.extended_metadata_collection:
        job_outputs.set_metadata()
        return True
    try:
        job_outputs.set_metadata()
    except Exception:
        log.info("Setting metadata without the model failed, setting it with the model", exc_info=True)
        return False
    return True


@dataclass
class JobOutputs:
    """The outputs of a job loaded without the model, and with extended metadata their job."""

    context: JobOutputsContext
    outputs: dict[str, OutputDataset]
    output_collections: dict[str, OutputHistoryCollection | OutputCollection] = field(default_factory=dict)
    job: OutputJob | None = None
    export_store: OutputsExportStore | None = None
    job_context: OutputsJobContext | None = None

    def set_metadata(self) -> None:
        """Set the metadata of the outputs, and with extended metadata store and export them with the job.

        With extended metadata, first fill in the outputs the job lists in its galaxy.json.
        In directory mode, raise if setting the metadata of an output failed.
        """
        context = self.context
        discovery_failed = False
        if self.job:
            assert self.job_context
            discovery_failed = context.discover_outputs(
                self.job_context, self.outputs, self.output_collections, self.job
            )
            context.finish_job(self.job)
        # The outputs the job lists in its galaxy.json are set from the files it lists there.
        context.record_unnamed_outputs(
            context.tool_provided_metadata.get_unnamed_outputs(), context.tool_job_working_directory / "working"
        )
        set_meta_kwds = None
        for output_name, output_dict in context.metadata_params["outputs"].items():
            set_meta_kwds = set_output_metadata(context, output_name, output_dict, self.outputs[output_name])
            if not self.export_store:
                results_path = context.tool_job_working_directory / "metadata" / f"metadata_results_{output_name}"
                with open(results_path) as f:
                    succeeded, message = json.load(f)
                if not succeeded:
                    raise Exception(f"Setting metadata of output {output_name} failed: {message}")
        if self.export_store:
            self.export_store.push_metadata_files()
            self.export_store.finalize(discovery_failed=discovery_failed)
        else:
            # As set_metadata_portable, with the set_meta keyword arguments of the last output.
            def set_meta(new_dataset_instance, file_dict):
                context.set_meta(new_dataset_instance, file_dict, set_meta_kwds)

            tool_job_working_directory = context.tool_job_working_directory
            write_job_metadata(
                tool_job_working_directory,
                tool_job_working_directory / context.metadata_params["job_metadata"],
                set_meta,
                context.tool_provided_metadata,
                partial(OutputDataset.for_file, context.datatypes_registry),
            )


def load_job_outputs(tool_job_working_directory: Path) -> JobOutputs:
    """Load the outputs of a job, and with extended metadata their job, without the model.

    Raise :class:`UnsupportedOutputError` if setting their metadata needs the model. Nothing in the
    job directory or the object store has changed then, so :func:`set_metadata_portable` can set it.
    """
    metadata_directory = tool_job_working_directory / "metadata"
    extended_metadata_collection = (metadata_directory / "object_store_conf.json").exists()
    metadata_params = get_metadata_params(tool_job_working_directory)
    outputs = metadata_params["outputs"]
    tool_provided_metadata = load_tool_provided_metadata(tool_job_working_directory, metadata_params)
    may_create_datasets = False
    if tool_provided_metadata.get_unnamed_outputs() and not metadata_params.get("allows_unnamed_outputs", True):
        # set_metadata_portable fails the job with a job message.
        raise UnsupportedOutputError("The tool may not provide outputs it does not declare")
    if extended_metadata_collection:
        # With extended metadata the metadata process discovers outputs, in directory mode Galaxy does.
        may_create_datasets = _ensure_supported_discovery(
            tool_job_working_directory, metadata_params, tool_provided_metadata
        )
    output_collection_security_error = None
    try:
        ensure_output_paths_in_job_directory(tool_job_working_directory, metadata_params)
    except OutputCollectionSecurityError as e:
        # Setting their metadata fails the job's outputs, and discovering outputs the job with a job message.
        output_collection_security_error = e

    metadata_tmp_files_dir = job_metadata_directory(tool_job_working_directory)
    # Legacy handling for datatypes that don't pass metadata_tmp_files_dir from set_meta kwargs
    # to MetadataTempFile constructor. Remove if we ever remove TS datatypes.
    MetadataTempFile.tmp_dir = metadata_tmp_files_dir
    datatypes_registry = load_datatypes_registry(tool_job_working_directory / metadata_params["datatypes_config"])
    object_store = build_object_store(tool_job_working_directory) if extended_metadata_collection else None
    exported = ModelStoreDirectory(metadata_directory / "outputs_new")
    datasets_attrs = exported.read(ATTRS_FILENAME_DATASETS)
    output_datasets = load_output_datasets(datasets_attrs, outputs, datatypes_registry, object_store)
    context = JobOutputsContext(
        tool_job_working_directory=tool_job_working_directory,
        metadata_params=metadata_params,
        tool_provided_metadata=tool_provided_metadata,
        datatypes_registry=datatypes_registry,
        metadata_tmp_files_dir=metadata_tmp_files_dir,
        extended_metadata_collection=extended_metadata_collection,
        object_store=object_store,
        output_collection_security_error=output_collection_security_error,
    )
    if not extended_metadata_collection:
        return JobOutputs(context, output_datasets)

    for output_name, dataset in output_datasets.items():
        _ensure_supported_output(output_name, outputs[output_name], dataset, tool_provided_metadata)
        if may_create_datasets and dataset.dataset.store_by != "uuid":
            # Without the model, the datasets it creates have no id to store them by.
            raise UnsupportedOutputError(f"The object store of output {output_name} does not store datasets by uuid")
    jobs_attrs = exported.read(ATTRS_FILENAME_JOBS)
    if len(jobs_attrs) != 1:
        raise UnsupportedOutputError(f"Expected the attributes of one job, found {len(jobs_attrs)}")
    collections_attrs = exported.read(ATTRS_FILENAME_COLLECTIONS)
    job = OutputJob(jobs_attrs[0], datasets_attrs, collections_attrs)
    output_collections = load_output_collections(collections_attrs, metadata_params["output_collections"])
    context.export_store = export_store = OutputsExportStore(str(metadata_directory / "outputs_populated"), job)
    context.check_job_output(is_celery_task=False)
    assert object_store
    input_datasets = load_input_datasets(datasets_attrs, job, datatypes_registry)
    _ensure_supported_sources(metadata_params, job, input_datasets)
    job_context = OutputsJobContext(
        metadata_params,
        tool_provided_metadata,
        output_datasets,
        output_collections,
        input_datasets,
        job,
        export_store,
        object_store,
        datatypes_registry,
        str(tool_job_working_directory / "working"),
        context.final_job_state,
    )
    return JobOutputs(context, output_datasets, output_collections, job, export_store, job_context)


def _ensure_supported_discovery(
    tool_job_working_directory: Path, metadata_params: dict[str, Any], tool_provided_metadata: BaseToolProvidedMetadata
) -> bool:
    """Raise :class:`UnsupportedOutputError` if discovering the outputs of the job needs the model.

    Return whether the job may create datasets: for the files its outputs discover, or that it lists
    in its galaxy.json without an output to fill in. The datasets it lists for outputs Galaxy created
    before the job, as a data fetch job does, are filled in.
    """
    may_create_datasets = _ensure_supported_unnamed_outputs(metadata_params, tool_provided_metadata)
    tool_dict = metadata_params["tool"]
    working_directory = tool_job_working_directory / "working"
    for output_name in metadata_params["outputs"]:
        output_def = tool_dict["outputs"].get(output_name)
        if output_def is None:
            # Outputs the tool does not declare, such as collection elements, discover by the default pattern.
            discovers_by_default_pattern = True
        else:
            discover_datasets = output_def.get("discover_datasets") or []
            if not all(_is_default_dataset_collector(description) for description in discover_datasets):
                may_create_datasets = True
            # The outputs of legacy tools discover by the default pattern.
            discovers_by_default_pattern = bool(discover_datasets)
        if (
            discovers_by_default_pattern
            and os.path.isdir(working_directory)
            and any(name.startswith("primary_") for name in os.listdir(working_directory))
        ):
            # The default pattern matches primary_<id>_<designation>_... in the working directory.
            may_create_datasets = True
    for collection_name in metadata_params["output_collections"]:
        collection_def = tool_dict["output_collections"].get(collection_name)
        if collection_def and collection_def["structure"].get("discover_datasets"):
            may_create_datasets = True
    for name in (*metadata_params["outputs"], *metadata_params["output_collections"]):
        for dataset in tool_provided_metadata.get_new_datasets(name):
            if dataset.get("tags"):
                raise UnsupportedOutputError("The job provided tags for a dataset")
            if dataset.get("link_data_only"):
                raise UnsupportedOutputError("The job provided a dataset to link to")
    return may_create_datasets


def _ensure_supported_sources(
    metadata_params: dict[str, Any], job: OutputJob, inputs: dict[str, OutputDataset]
) -> None:
    """Raise :class:`UnsupportedOutputError` if the elements an output collection discovers take their
    format or metadata from an input that the metadata process has no stand-in for.

    Without the model, the inputs are history datasets without metadata files.
    """
    tool_dict = metadata_params["tool"]
    for collection_name in metadata_params["output_collections"]:
        output_def = tool_dict["output_collections"].get(collection_name)
        if not output_def or not output_def["structure"].get("discover_datasets"):
            continue
        metadata_source = output_def.get("metadata_source")
        if metadata_source and (metadata_source not in inputs or inputs[metadata_source].has_metadata_files):
            raise UnsupportedOutputError(f"Output {output_def['name']} copies the metadata of input {metadata_source}")
        format_source = output_def.get("format_source")
        if format_source and format_source.split("[")[0] in job.input_dataset_collection_mapping:
            raise UnsupportedOutputError(f"Output {output_def['name']} takes its format from a collection")


def _ensure_supported_unnamed_outputs(
    metadata_params: dict[str, Any], tool_provided_metadata: BaseToolProvidedMetadata
) -> bool:
    """Raise :class:`UnsupportedOutputError` if creating the datasets in the job's galaxy.json needs the model.

    Return whether it lists datasets that are not outputs of the job.
    """
    unnamed_outputs = tool_provided_metadata.get_unnamed_outputs()
    if not unnamed_outputs:
        return False
    output_ids = {
        output["id"]
        for output in metadata_params["outputs"].values()
        if output.get("model_class", "HistoryDatasetAssociation") == "HistoryDatasetAssociation"
    }
    output_collection_ids = {
        output_collection["id"]
        for output_collection in metadata_params["output_collections"].values()
        if output_collection["model_class"] == "HistoryDatasetCollectionAssociation"
    }
    creates_datasets = False
    for unnamed_output in unnamed_outputs:
        destination = unnamed_output.get("destination", {})
        destination_type = destination.get("type")
        if destination_type == "hdca":
            if destination.get("object_id") not in output_collection_ids:
                raise UnsupportedOutputError("The job provided datasets for a collection that is not among its outputs")
            # The datasets of the elements are new.
            creates_datasets = True
        elif destination_type == "library_folder":
            creates_datasets = True
        elif destination_type != "hdas":
            raise UnsupportedOutputError(f"The job provided datasets for a destination of type {destination_type}")
        elements = unnamed_output.get("elements", [])
        if destination_type == "hdas" and any("elements" in element for element in elements):
            raise UnsupportedOutputError("The job provided nested datasets")
        for element in _unnamed_output_datasets(elements):
            object_id = element.get("object_id")
            if object_id is None:
                creates_datasets = True
            elif object_id not in output_ids:
                raise UnsupportedOutputError("The job provided datasets for objects that are not among its outputs")
            if element.get("tags"):
                raise UnsupportedOutputError("The job provided tags for a dataset")
            if element.get("link_data_only"):
                raise UnsupportedOutputError("The job provided a dataset to link to")
    return creates_datasets


def _unnamed_output_datasets(elements: list[dict[str, Any]]) -> Iterator[dict[str, Any]]:
    """Return the datasets among the elements of an unnamed output, and among the elements of those."""
    for element in elements:
        if "elements" in element:
            yield from _unnamed_output_datasets(element["elements"])
        else:
            yield element


def _is_default_dataset_collector(description: dict[str, Any]) -> bool:
    return (
        description.get("discover_via") == "pattern"
        and description.get("pattern") == DEFAULT_EXTRA_FILENAME_PATTERN
        and not description.get("directory")
        and not description.get("recurse")
    )


def _ensure_supported_output(
    output_name: str,
    output_dict: dict[str, Any],
    dataset: OutputDataset,
    tool_provided_metadata: BaseToolProvidedMetadata,
) -> None:
    """Raise :class:`UnsupportedOutputError` if setting the metadata of the output needs the model."""
    if output_dict.get("model_class", "HistoryDatasetAssociation") != "HistoryDatasetAssociation":
        raise UnsupportedOutputError(f"Output {output_name} is not a history dataset")
    file_dict = tool_provided_metadata.get_dataset_meta(output_name, dataset.dataset.id, dataset.dataset.uuid)
    extensions = {file_dict.get("ext", dataset.extension)}
    # Discovering the datasets the job lists in its galaxy.json gives them the extension listed there.
    for unnamed_output in tool_provided_metadata.get_unnamed_outputs():
        for element in unnamed_output.get("elements", []):
            if element.get("object_id") == dataset.id and element.get("ext"):
                extensions.add(element["ext"])
    for extension in extensions:
        if extension == "_sniff_" and dataset.dataset.store_by != "uuid":
            # The datatype it sniffs may have metadata files.
            raise UnsupportedOutputError(f"The datatype of output {output_name} is sniffed, and files are stored by id")
        datatype = dataset.datatypes_registry.get_datatype_by_extension_or_default(extension)
        if dataset.dataset.store_by != "uuid" and any(
            isinstance(spec.param, FileParameter) for spec in datatype.metadata_spec.values()
        ):
            # Without the model, metadata files have no id to store them by.
            raise UnsupportedOutputError(f"Output {output_name} may have metadata files, which are stored by id")


def validate_and_load_datatypes_config(datatypes_config):
    datatypes_registry = load_datatypes_registry(datatypes_config)
    galaxy.model.set_datatypes_registry(datatypes_registry)
    return datatypes_registry


def load_datatypes_registry(datatypes_config) -> galaxy.datatypes.registry.Registry:
    galaxy_root = os.path.abspath(os.path.join(os.path.dirname(__file__), os.pardir, os.pardir, os.pardir))

    if not os.path.exists(datatypes_config):
        # Hack for Pulsar on usegalaxy.org, drop ASAP.
        datatypes_config = "configs/registry.xml"

    if not os.path.exists(datatypes_config):
        print(
            f"Metadata setting failed because registry.xml [{datatypes_config}] could not be found. You may retry setting metadata."
        )
        sys.exit(1)
    datatypes_registry = galaxy.datatypes.registry.Registry()
    datatypes_registry.load_datatypes(
        root_dir=galaxy_root,
        config=datatypes_config,
        use_build_sites=False,
        use_converters=False,
        use_display_applications=False,
    )
    return datatypes_registry


def load_tool_provided_metadata(
    tool_job_working_directory: Path, metadata_params: dict[str, Any]
) -> BaseToolProvidedMetadata:
    """Load the metadata the tool provided for the job, e.g. in ``galaxy.json``."""
    return load_job_metadata(
        tool_job_working_directory / metadata_params["job_metadata"],
        metadata_params.get("provided_metadata_style"),
        # Params created before capability serialization omitted this key and
        # always loaded tool-provided metadata. Keep already-running jobs viable.
        uses_tool_provided_metadata=metadata_params.get("uses_tool_provided_metadata", True),
        job_working_directory=tool_job_working_directory / "working",
    )


def ensure_output_paths_in_job_directory(tool_job_working_directory: Path, metadata_params: dict[str, Any]) -> None:
    """Raise :class:`OutputCollectionSecurityError` if the job wrote an output outside its directory."""
    for output_dict in metadata_params["outputs"].values():
        for output_path in (output_dict["filename_override"], output_dict.get("filename_fallback")):
            if output_path:
                ensure_job_path_in_job_directory(output_path, tool_job_working_directory)


def load_job_metadata(
    job_metadata: StrPath,
    provided_metadata_style: str | None,
    uses_tool_provided_metadata: bool,
    job_working_directory: StrPath,
) -> BaseToolProvidedMetadata:
    if not uses_tool_provided_metadata:
        return NullToolProvidedMetadata()
    ensure_path_in_directory(job_metadata, job_working_directory)
    return parse_tool_provided_metadata(job_metadata, provided_metadata_style=provided_metadata_style)


class NewDatasetInstance(Protocol):
    def __call__(
        self, id: int, file_name: str, extra_files_path: str | None, extension: str
    ) -> HistoryDatasetAssociation | OutputDataset: ...


def new_model_dataset_instance(
    id: int, file_name: str, extra_files_path: str | None, extension: str
) -> HistoryDatasetAssociation:
    """Return a history dataset for a file the job lists in its galaxy.json, to set its metadata on."""
    new_dataset = Dataset(id=id, external_filename=file_name)
    if extra_files_path is not None:
        new_dataset._extra_files_path = extra_files_path
    new_dataset.state = new_dataset.states.OK
    return HistoryDatasetAssociation(id=id, dataset=new_dataset, extension=extension)


def write_job_metadata(
    tool_job_working_directory,
    job_metadata,
    set_meta,
    tool_provided_metadata,
    new_dataset_instance: NewDatasetInstance = new_model_dataset_instance,
):
    for i, file_dict in enumerate(tool_provided_metadata.get_new_datasets_for_metadata_collection(), start=1):
        filename = file_dict["filename"]
        new_dataset_filename = os.path.join(tool_job_working_directory, "working", filename)
        extra_files = file_dict.get("extra_files", None)
        extra_files_path = None
        if extra_files is not None:
            extra_files_path = os.path.join(tool_job_working_directory, "outputs", extra_files)
        dataset_instance = new_dataset_instance(
            -i, new_dataset_filename, extra_files_path, file_dict.get("ext", "data")
        )
        set_meta(dataset_instance, file_dict)
        file_dict["metadata"] = json.loads(
            dataset_instance.metadata.to_JSON_dict()
        )  # storing metadata in external form, need to turn back into dict, then later jsonify

    tool_provided_metadata.rewrite()
