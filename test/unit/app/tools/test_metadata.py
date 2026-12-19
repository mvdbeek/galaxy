import json
import os
import shutil
import subprocess
import sys
from decimal import Decimal
from types import SimpleNamespace

import pytest
from sqlalchemy import select

from galaxy import model
from galaxy.app_unittest_utils import tools_support
from galaxy.datatypes.registry import example_datatype_registry_for_sample
from galaxy.job_execution.datasets import DatasetPath
from galaxy.metadata import get_metadata_compute_strategy
from galaxy.metadata.compare_paths import COMPARISON_FILENAME
from galaxy.metadata.output_datasets import (
    ExportedAttribute,
    load_output_datasets,
    OutputDatasetFile,
    OutputsExportStore,
    UnsupportedOutputError,
)
from galaxy.metadata.set_metadata import load_job_metadata
from galaxy.model.metadata import (
    MetadataTempFile,
    MetadataTempFilePathError,
)
from galaxy.model.store import (
    dataset_instance_edit_attrs,
    EditableObjects,
    get_import_model_store_for_directory,
    ImportOptions,
)
from galaxy.objectstore import ObjectStorePopulator
from galaxy.objectstore._caching_base import CachingConcreteObjectStore
from galaxy.objectstore.caching import (
    CacheShard,
    CacheShardManager,
)
from galaxy.tool_util.parser.yaml import YamlToolSource
from galaxy.tool_util.provided_metadata import NullToolProvidedMetadata
from galaxy.tool_util_models import UserToolSource
from galaxy.tools import create_tool_from_source
from galaxy.util import (
    galaxy_directory,
    safe_makedirs,
)
from galaxy.util.job_output_paths import (
    ensure_job_path_in_job_directory,
    InvalidDiscoveredFilePathError,
)
from galaxy.util.model_store_directory import DatasetEditAttrs
from galaxy.util.unittest import TestCase

REMOTE_METADATA_DIRECTORY = "/remote/job/metadata"
SET_METADATA_WITHOUT_MODEL = [
    sys.executable,
    "-c",
    (
        "import logging, sys; from galaxy.metadata.set_metadata import log, set_metadata_without_model; "
        # Shows why metadata could not be set without the model.
        "log.setLevel(logging.DEBUG); sys.exit(0 if set_metadata_without_model() else 1)"
    ),
]
# Appends to the files of the datasets that are discovered without the model.
SET_METADATA_WITH_WRONG_DISCOVERED_FILE = [
    sys.executable,
    "-c",
    (
        "import galaxy.job_execution.set_metadata as entry_point; "
        "from galaxy.metadata.output_datasets import OutputsJobContext; "
        "finalize_storage = OutputsJobContext.finalize_storage\n"
        "def finalize_and_append(self, primary_data, **kwds):\n"
        "    finalize_storage(self, primary_data=primary_data, **kwds)\n"
        "    open(primary_data.get_file_name(), 'a').write('appended')\n"
        "OutputsJobContext.finalize_storage = finalize_and_append\n"
        "entry_point.set_metadata()"
    ),
]
# Renames the elements of the collections populated without the model.
SET_METADATA_WITH_WRONG_ELEMENT_IDENTIFIER = [
    sys.executable,
    "-c",
    (
        "import galaxy.job_execution.set_metadata as entry_point; "
        "from galaxy.metadata.output_datasets import OutputCollectionElement; "
        "serialize = OutputCollectionElement.serialize; "
        "OutputCollectionElement.serialize = lambda self, *args: {**serialize(self, *args), 'element_identifier': 'x'}; "
        "entry_point.set_metadata()"
    ),
]
# Appends to the files of the outputs whose metadata is set without the model.
SET_METADATA_WITH_WRONG_OUTPUT_FILE = [
    sys.executable,
    "-c",
    (
        "import galaxy.job_execution.set_metadata as entry_point; "
        "from galaxy.metadata.set_metadata import JobOutputs; "
        "set_metadata = JobOutputs.set_metadata\n"
        "def set_metadata_and_append(self):\n"
        "    set_metadata(self)\n"
        "    for dataset in self.outputs.values():\n"
        "        open(dataset.get_file_name(), 'a').write('appended')\n"
        "JobOutputs.set_metadata = set_metadata_and_append\n"
        "entry_point.set_metadata()"
    ),
]
# Appends to an extra file of the outputs whose metadata is set without the model.
SET_METADATA_WITH_WRONG_EXTRA_FILE = [
    sys.executable,
    "-c",
    (
        "import os; "
        "import galaxy.job_execution.set_metadata as entry_point; "
        "from galaxy.metadata.set_metadata import JobOutputs; "
        "set_metadata = JobOutputs.set_metadata\n"
        "def set_metadata_and_append(self):\n"
        "    set_metadata(self)\n"
        "    for dataset in self.outputs.values():\n"
        "        open(os.path.join(dataset.extra_files_path, 'Log'), 'a').write('appended')\n"
        "JobOutputs.set_metadata = set_metadata_and_append\n"
        "entry_point.set_metadata()"
    ),
]
SET_METADATA_WITH_WRONG_FILE_SIZE = [
    sys.executable,
    "-c",
    (
        "import galaxy.job_execution.set_metadata as entry_point; "
        "from galaxy.metadata.output_datasets import OutputDatasetFile; "
        "serialize = OutputDatasetFile.serialize; "
        "OutputDatasetFile.serialize = lambda self, *args: {**serialize(self, *args), 'file_size': 1}; "
        "entry_point.set_metadata()"
    ),
]


class MissingRemoteCachingObjectStore(CachingConcreteObjectStore):
    def __init__(self, cache_path):
        self._cache_shards = CacheShardManager([CacheShard(path=cache_path, weight=1, size=-1)])
        self.config = SimpleNamespace(umask=0o002, gid=-1)
        self.cache_updated_data = True
        self.store_by = "id"
        self.extra_dirs = {}

    def _get_remote_size(self, rel_path):
        return 0

    def _exists_remotely(self, rel_path):
        return False

    def _download(self, rel_path, *, cache_path, cache_target):
        return False

    def _push_string_to_path(self, rel_path, from_string):
        return True

    def _push_file_to_path(self, rel_path, source_file):
        return True

    def _delete_existing_remote(self, rel_path):
        return True

    def _delete_remote_all(self, rel_path):
        return True


OUTPUTS = {"out_file1": {"id": 2, "model_class": "HistoryDatasetAssociation"}}


def _output_dataset_attrs(**attrs):
    dataset_attrs = {
        "id": 2,
        "model_class": "HistoryDatasetAssociation",
        "name": "out",
        "extension": "tabular",
        "info": None,
        "blurb": "queued",
        "peek": None,
        "designation": "out_file1",
        "visible": True,
        "metadata": {"dbkey": "hg19"},
        "dataset": {"id": 3, "state": "queued", "uuid": "b11f02c0-b6b4-4bc1-bfb7-b70f1e9db029", "purged": True},
    }
    dataset_attrs.update(attrs)
    return {k: v for k, v in dataset_attrs.items() if v is not ...}


def test_load_output_datasets():
    datatypes_registry = example_datatype_registry_for_sample()
    output_datasets = load_output_datasets([_output_dataset_attrs()], OUTPUTS, datatypes_registry)

    dataset = output_datasets["out_file1"]
    assert dataset.datatype is datatypes_registry.get_datatype_by_extension("tabular")
    assert dataset.dbkey == "hg19"
    assert dataset.state == "queued"
    assert dataset.dataset.id == 3
    assert dataset.dataset.uuid == "b11f02c0-b6b4-4bc1-bfb7-b70f1e9db029"
    # Like the model store import, which does not import purged.
    assert not dataset.dataset.purged


def test_output_dataset_file_writes_back_what_galaxy_imports():
    exported = {name for name, value in vars(OutputDatasetFile).items() if isinstance(value, ExportedAttribute)}
    # The hashes and sources are objects that serialize themselves.
    assert exported | {"hashes", "sources"} == set(DatasetEditAttrs.__annotations__)

    dataset = load_output_datasets([_output_dataset_attrs()], OUTPUTS, example_datatype_registry_for_sample())[
        "out_file1"
    ].dataset
    dataset.file_size = Decimal(12)
    serialized = dataset.serialize(OutputsExportStore.id_encoder, OutputsExportStore.serialization_options)
    assert serialized["file_size"] == 12
    edited = dataset_instance_edit_attrs.validate_python(
        {"model_class": "HistoryDatasetAssociation", "id": 1, "dataset": serialized}
    )
    assert edited["dataset"] == {key: serialized[key] for key in DatasetEditAttrs.__annotations__ if key in serialized}


@pytest.mark.parametrize(
    "attrs",
    [
        {"model_class": "LibraryDatasetDatasetAssociation"},
        {"dataset": ...},
        {"metadata": None, "metadata_deferred": True},
        {"metadata": {"dbkey": "?", "bam_index": {"model_class": "MetadataFile", "uuid": "b11f02c0"}}},
    ],
)
def test_load_output_datasets_needs_model(attrs):
    with pytest.raises(UnsupportedOutputError):
        load_output_datasets([_output_dataset_attrs(**attrs)], OUTPUTS, example_datatype_registry_for_sample())


def test_extended_metadata_rejects_metadata_file_symlink_outside_working_directory(
    tmp_path,
):
    working_directory = tmp_path / "working"
    working_directory.mkdir()
    outside_metadata = tmp_path / "outside.json"
    outside_metadata.write_text("{}")
    metadata_symlink = working_directory / "galaxy.json"
    metadata_symlink.symlink_to(outside_metadata)

    with pytest.raises(InvalidDiscoveredFilePathError):
        load_job_metadata(
            metadata_symlink,
            "default",
            uses_tool_provided_metadata=True,
            job_working_directory=working_directory,
        )


def test_job_path_may_link_inside_job_directory(tmp_path):
    job_directory = tmp_path / "job"
    (job_directory / "working").mkdir(parents=True)
    (job_directory / "outputs").mkdir()
    (job_directory / "working" / "real.txt").write_text("real")
    output = job_directory / "outputs" / "dataset.dat"
    output.symlink_to("../working/real.txt")

    ensure_job_path_in_job_directory(output, job_directory)


@pytest.mark.parametrize("dangling", [False, True])
def test_job_path_cannot_link_outside_job_directory(tmp_path, dangling):
    job_directory = tmp_path / "job"
    (job_directory / "outputs").mkdir(parents=True)
    outside = tmp_path / "outside.txt"
    if not dangling:
        outside.write_text("outside")
    output = job_directory / "outputs" / "dataset.dat"
    output.symlink_to(outside)

    with pytest.raises(InvalidDiscoveredFilePathError):
        ensure_job_path_in_job_directory(output, job_directory)


def test_job_path_cannot_escape_through_linked_directory(tmp_path):
    job_directory = tmp_path / "job"
    job_directory.mkdir()
    outside_directory = tmp_path / "outside"
    outside_directory.mkdir()
    (outside_directory / "dataset.dat").write_text("outside")
    (job_directory / "outputs").symlink_to(outside_directory)

    with pytest.raises(InvalidDiscoveredFilePathError):
        ensure_job_path_in_job_directory(job_directory / "outputs" / "dataset.dat", job_directory)


def test_job_path_check_follows_links_above_job_directory(tmp_path):
    real_jobs_directory = tmp_path / "real_jobs"
    (real_jobs_directory / "job" / "outputs").mkdir(parents=True)
    (tmp_path / "jobs").symlink_to(real_jobs_directory)
    outside = tmp_path / "outside.txt"
    outside.write_text("outside")
    output = tmp_path / "jobs" / "job" / "outputs" / "dataset.dat"
    output.symlink_to(outside)

    with pytest.raises(InvalidDiscoveredFilePathError):
        ensure_job_path_in_job_directory(output, real_jobs_directory / "job")


def test_job_path_check_ignores_paths_outside_job_directory(tmp_path):
    job_directory = tmp_path / "job"
    job_directory.mkdir()
    object_store_path = tmp_path / "objects" / "dataset.dat"
    object_store_path.parent.mkdir()
    object_store_path.symlink_to(tmp_path / "elsewhere.txt")

    ensure_job_path_in_job_directory(object_store_path, job_directory)


class TestMetadata(TestCase, tools_support.UsesTools):
    def setUp(self):
        super().setUp()
        self.setup_app()
        model.Dataset.object_store = self.app.object_store
        job = model.Job()
        sa_session = self.app.model.session
        sa_session.add(job)
        history = model.History()
        job.history = history
        sa_session.commit()
        self.job = job
        self.history = history
        self.job_working_directory = os.path.join(self.test_directory, "job_working")
        self.tool_working_directory = os.path.join(self.job_working_directory, "working")
        os.mkdir(self.job_working_directory)
        os.mkdir(self.tool_working_directory)

    def tearDown(self):
        super().tearDown()
        self.metadata_compute_strategy = None

    def test_simple_output_directory(self):
        self.app.config.metadata_strategy = "directory"
        self._test_simple_output()

    def test_simple_output_extended(self):
        self.app.config.metadata_strategy = "extended"
        self._test_simple_output()

    def test_setup_does_not_sync_empty_job_output(self):
        self.app.config.metadata_strategy = "directory"
        source_file_name = os.path.join(galaxy_directory(), "test/functional/tools/for_workflows/cat.xml")
        self._init_tool_for_path(source_file_name)
        output_dataset = self._create_output_dataset(extension="txt")
        object_store = MissingRemoteCachingObjectStore(os.path.join(self.test_directory, "remote_cache"))
        object_store.create(output_dataset.dataset)
        output_path = object_store.get_filename(output_dataset.dataset, sync_cache=False)

        output_dataset.dataset.object_store = object_store
        self.metadata_command({"out_file1": output_dataset})

        assert os.path.exists(output_path)
        assert os.path.getsize(output_path) == 0
        with open(os.path.join(self.job_working_directory, "metadata", "params.json")) as f:
            metadata_params = json.load(f)
        assert metadata_params["outputs"]["out_file1"]["filename_override"] == output_path

    def _test_simple_output(self):
        source_file_name = os.path.join(galaxy_directory(), "test/functional/tools/for_workflows/cat.xml")
        self._init_tool_for_path(source_file_name)
        output_dataset = self._create_output_dataset(
            extension="fasta",
        )
        sa_session = self.app.model.session
        sa_session.commit()
        output_datasets = {
            "out_file1": output_dataset,
        }
        command = self.metadata_command(output_datasets)
        self._write_output_dataset_contents(output_dataset, ">seq1\nGCTGCATG\n")
        self._write_job_files()
        self.exec_metadata_command(command)
        assert self.metadata_compute_strategy
        metadata_set_successfully = self.metadata_compute_strategy.external_metadata_set_successfully(
            output_dataset,
            "out_file1",
            sa_session,
            working_directory=self.job_working_directory,
        )
        assert metadata_set_successfully
        self.metadata_compute_strategy.load_metadata(
            output_dataset,
            "out_file1",
            sa_session,
            working_directory=self.job_working_directory,
        )
        assert output_dataset.metadata.data_lines == 2
        assert output_dataset.metadata.sequences == 1

    def test_primary_dataset_output_extension_directory(self):
        self.app.config.metadata_strategy = "directory"
        self._test_primary_dataset_output_extension()

    def _test_primary_dataset_output_extension(self):
        source_file_name = os.path.join(galaxy_directory(), "test/functional/tools/for_workflows/cat.xml")
        self._init_tool_for_path(source_file_name)
        self.tool.uses_tool_provided_metadata = True
        # setting extension to 'auto' here, results in the extension specified in
        # galaxy.json (below) being respected.
        output_dataset = self._create_output_dataset(
            extension="auto",
        )
        sa_session = self.app.model.session
        sa_session.commit()
        output_datasets = {
            "out_file1": output_dataset,
        }
        command = self.metadata_command(output_datasets)
        self._write_galaxy_json(
            f"""{{"type": "dataset", "dataset_id": "{output_dataset.dataset.id}", "name": "my dynamic name", "ext": "fasta", "info": "my dynamic info"}}"""
        )
        self._write_output_dataset_contents(output_dataset, ">seq1\nGCTGCATG\n")
        self._write_job_files()
        self.exec_metadata_command(command)
        assert self.metadata_compute_strategy
        metadata_set_successfully = self.metadata_compute_strategy.external_metadata_set_successfully(
            output_dataset,
            "out_file1",
            sa_session,
            working_directory=self.job_working_directory,
        )
        assert metadata_set_successfully
        output_dataset.extension = "fasta"  # gets done in job finish...
        self.metadata_compute_strategy.load_metadata(
            output_dataset,
            "out_file1",
            sa_session,
            working_directory=self.job_working_directory,
        )
        assert output_dataset.metadata.data_lines == 2
        assert output_dataset.metadata.sequences == 1

    def test_primary_dataset_output_metadata_override_directory(self):
        self.app.config.metadata_strategy = "directory"
        self._test_primary_dataset_output_metadata_override()

    def test_primary_dataset_output_metadata_override_extended(self):
        self.app.config.metadata_strategy = "extended"
        self._test_primary_dataset_output_metadata_override()

    def _test_primary_dataset_output_metadata_override(self):
        source_file_name = os.path.join(galaxy_directory(), "test/functional/tools/for_workflows/cat.xml")
        self._init_tool_for_path(source_file_name)
        self.tool.uses_tool_provided_metadata = True
        output_dataset = self._create_output_dataset(
            extension="auto",
        )
        sa_session = self.app.model.session
        sa_session.commit()
        output_datasets = {
            "out_file1": output_dataset,
        }
        command = self.metadata_command(output_datasets)
        self._write_galaxy_json(
            f"""{{"type": "dataset", "dataset_id": "{output_dataset.dataset.id}", "name": "my dynamic name", "ext": "fasta", "info": "my dynamic info", "metadata": {{"sequences": 42}}}}"""
        )
        self._write_output_dataset_contents(output_dataset, ">seq1\nGCTGCATG\n")
        self._write_job_files()
        self.exec_metadata_command(command)
        assert self.metadata_compute_strategy
        metadata_set_successfully = self.metadata_compute_strategy.external_metadata_set_successfully(
            output_dataset,
            "out_file1",
            sa_session,
            working_directory=self.job_working_directory,
        )
        assert metadata_set_successfully
        output_dataset.extension = "fasta"  # get done in job finish...
        self.metadata_compute_strategy.load_metadata(
            output_dataset,
            "out_file1",
            sa_session,
            working_directory=self.job_working_directory,
        )
        assert output_dataset.metadata.data_lines == 2
        assert output_dataset.metadata.sequences == 42

    def test_extended_metadata_ignores_metadata_file_when_disabled(self):
        self.app.config.metadata_strategy = "extended"
        source_file_name = os.path.join(galaxy_directory(), "test/functional/tools/for_workflows/cat.xml")
        self._init_tool_for_path(source_file_name)
        self.tool.uses_tool_provided_metadata = False
        output_dataset = self._create_output_dataset(extension="fasta")
        self.app.model.session.commit()
        command = self.metadata_command({"out_file1": output_dataset})
        self._write_galaxy_json(
            f"""{{"type": "dataset", "dataset_id": "{output_dataset.dataset.id}", "metadata": {{"sequences": 42}}}}"""
        )
        self._write_output_dataset_contents(output_dataset, ">seq1\nGCTGCATG\n")
        self._write_job_files()

        self.exec_metadata_command(command)

        assert self.metadata_compute_strategy
        assert self.metadata_compute_strategy.external_metadata_set_successfully(
            output_dataset,
            "out_file1",
            self.app.model.session,
            working_directory=self.job_working_directory,
        )
        self.metadata_compute_strategy.load_metadata(
            output_dataset,
            "out_file1",
            self.app.model.session,
            working_directory=self.job_working_directory,
        )
        assert output_dataset.metadata.sequences == 1

    def test_directory_metadata_regenerates_existing_metadata_file(self):
        self.app.config.metadata_strategy = "directory"
        source_file_name = os.path.join(galaxy_directory(), "test/functional/tools/for_workflows/cat.xml")
        self._init_tool_for_path(source_file_name)
        output_dataset = self._create_output_dataset(extension="bam")
        shutil.copy(os.path.join(galaxy_directory(), "test-data/1.bam"), output_dataset.dataset.get_file_name())
        stale_index = os.path.join(self.test_directory, "stale.bai")
        with open(stale_index, "w") as f:
            f.write("stale index")
        output_dataset.metadata.from_JSON_dict(
            json_dict={"bam_index": MetadataTempFile.from_JSON({"kwds": {}, "filename": stale_index})}
        )
        self.app.model.session.commit()
        command = self.metadata_command({"out_file1": output_dataset})
        self._write_job_files()
        # The output already has a metadata file, setting metadata needs the model.
        assert self._run_in_job_directory(SET_METADATA_WITHOUT_MODEL) == 1
        self.exec_metadata_command(command)
        assert self.metadata_compute_strategy
        assert self.metadata_compute_strategy.external_metadata_set_successfully(
            output_dataset,
            "out_file1",
            self.app.model.session,
            working_directory=self.job_working_directory,
        )

        self.metadata_compute_strategy.load_metadata(
            output_dataset,
            "out_file1",
            self.app.model.session,
            working_directory=self.job_working_directory,
        )

        with open(output_dataset.metadata.bam_index.get_file_name(), "rb") as f:
            assert f.read(4) == b"BAI\x01"

    @pytest.mark.parametrize("metadata_strategy", ["directory", "extended"])
    @pytest.mark.parametrize(
        "extension,test_data",
        [
            ("bam", "1.bam"),
            ("bed", "1.bed"),
            ("fasta", "1.fasta"),
            ("fastqsanger", "1.fastqsanger"),
            ("sam", "1.sam"),
            ("tabular", "1.tabular"),
        ],
    )
    def test_metadata_without_model_matches_model(self, metadata_strategy, extension, test_data):
        self._setup_metadata_output(metadata_strategy, extension, test_data)

        assert self._compare_metadata_paths() == []
        assert self._metadata_result("out_file1") == [True, "Metadata has been set successfully"]

    def test_metadata_paths_comparison_reports_differences(self):
        self._setup_metadata_output("extended", "tabular", "1.tabular")
        file_size = os.path.getsize(os.path.join(galaxy_directory(), "test-data", "1.tabular"))

        differences = self._compare_metadata_paths(SET_METADATA_WITH_WRONG_FILE_SIZE)
        assert differences == [
            {
                "name": "outputs_populated/datasets_attrs.txt[0]/dataset/file_size",
                "with_model": file_size,
                "without_model": 1,
            }
        ]

    def test_metadata_without_model_discovers_datasets(self):
        self._setup_discovered_outputs()

        assert self._compare_metadata_paths() == []
        assert self._metadata_result("sample") == [True, "Metadata has been set successfully"]

    def test_metadata_paths_comparison_reports_discovered_file_differences(self):
        self._setup_discovered_outputs()

        differences = self._compare_metadata_paths(SET_METADATA_WITH_WRONG_DISCOVERED_FILE)
        # The first file the output discovers is moved to the output, the others become new datasets.
        assert {difference["name"] for difference in differences} >= {
            "outputs_populated/datasets_attrs.txt[0]/dataset/content",
            "outputs_populated/datasets_attrs.txt[1]/dataset/content",
        }

    @pytest.mark.parametrize(
        "metadata_strategy,name",
        [
            ("directory", "output_files/out_file1/content"),
            ("extended", "outputs_populated/datasets_attrs.txt[0]/dataset/content"),
        ],
    )
    def test_metadata_paths_comparison_reports_output_file_differences(self, metadata_strategy, name):
        self._setup_metadata_output(metadata_strategy, "tabular", "1.tabular")

        differences = self._compare_metadata_paths(SET_METADATA_WITH_WRONG_OUTPUT_FILE)
        assert [difference["name"] for difference in differences] == [name]

    @pytest.mark.parametrize("metadata_strategy", ["directory", "extended"])
    def test_metadata_without_model_sniffs_output_datatype(self, metadata_strategy):
        self._setup_metadata_output(metadata_strategy, "_sniff_", "1.bam")

        assert self._compare_metadata_paths() == []
        assert self._metadata_result("out_file1") == [True, "Metadata has been set successfully"]
        if metadata_strategy == "extended":
            with open(
                os.path.join(self.job_working_directory, "metadata", "outputs_populated", "datasets_attrs.txt")
            ) as f:
                (dataset_attrs,) = json.load(f)
            assert dataset_attrs["extension"] == "bam"
            assert dataset_attrs["metadata"]["bam_index"]

    def test_metadata_without_model_sets_new_primary_dataset_metadata(self):
        self._setup_new_primary_dataset()

        assert self._compare_metadata_paths() == []
        with open(os.path.join(self.tool_working_directory, "galaxy.json")) as f:
            new_primary_dataset = json.loads(f.readline())
        assert new_primary_dataset["metadata"]["columns"] == 2

    @pytest.mark.skipif(sys.version_info < (3, 15), reason="The metadata process imports lazily from Python 3.15")
    def test_new_primary_dataset_metadata_does_not_import_model(self):
        self._setup_new_primary_dataset()

        self._assert_metadata_set_without_importing_model("out_file1")

    def test_metadata_without_model_fails_output_linking_outside_job_directory(self):
        self.app.config.metadata_strategy = "extended"
        source_file_name = os.path.join(galaxy_directory(), "test/functional/tools/for_workflows/cat.xml")
        self._init_tool_for_path(source_file_name)
        output_dataset = self._create_output_dataset(extension="txt")
        self.app.model.session.commit()
        # The job wrote its output as a link to a file outside its directory.
        outside = os.path.join(self.test_directory, "outside.txt")
        self._write_file(outside, "outside\n")
        output_path = os.path.join(self.tool_working_directory, "out_file1.dat")
        self.metadata_command({"out_file1": output_dataset}, false_paths={"out_file1": output_path})
        os.symlink(outside, output_path)
        self._write_job_files()

        assert self._compare_metadata_paths() == []
        succeeded, message = self._metadata_result("out_file1")
        assert not succeeded and "outside" in message
        with open(os.path.join(self.job_working_directory, "metadata", "outputs_populated", "jobs_attrs.txt")) as f:
            (job_attrs,) = json.load(f)
        assert job_attrs["state"] == "error"
        assert [message["type"] for message in job_attrs["job_messages"]] == ["output_collection_security"]

    def test_metadata_without_model_sets_composite_output_metadata(self):
        self._setup_composite_output()

        assert self._compare_metadata_paths() == []
        assert self._metadata_result("out_file1") == [True, "Metadata has been set successfully"]

    def test_metadata_paths_comparison_reports_extra_file_differences(self):
        self._setup_composite_output()

        differences = self._compare_metadata_paths(SET_METADATA_WITH_WRONG_EXTRA_FILE)
        assert [difference["name"] for difference in differences] == [
            "outputs_populated/datasets_attrs.txt[0]/dataset/extra_files/Log"
        ]

    @pytest.mark.parametrize("metadata_strategy", ["directory", "extended"])
    def test_metadata_without_model_fills_in_uploaded_output(self, metadata_strategy):
        self._setup_uploaded_output(metadata_strategy)

        assert self._compare_metadata_paths() == []
        assert self._metadata_result("out_file1") == [True, "Metadata has been set successfully"]

    def test_metadata_without_model_populates_fetched_collection(self):
        self._setup_fetched_collection()

        assert self._compare_metadata_paths() == []
        with open(
            os.path.join(self.job_working_directory, "metadata", "outputs_populated", "collections_attrs.txt")
        ) as f:
            (collection_attrs,) = json.load(f)
        collection = collection_attrs["collection"]
        assert collection["populated_state"] == "ok"
        assert [element["element_identifier"] for element in collection["elements"]] == ["forward", "reverse"]

    def test_metadata_without_model_populates_fetched_library_folder(self):
        self._setup_fetched_library_folder()

        assert self._compare_metadata_paths() == []
        populated = os.path.join(self.job_working_directory, "metadata", "outputs_populated")
        with open(os.path.join(populated, "library_folders_attrs.txt")) as f:
            (folder_attrs,) = json.load(f)
        assert folder_attrs["id"] == 1
        assert [dataset["name"] for dataset in folder_attrs["datasets"]] == ["1.tabular"]
        (nested_folder_attrs,) = folder_attrs["folders"]
        assert nested_folder_attrs["name"] == "nested"
        assert [dataset["name"] for dataset in nested_folder_attrs["datasets"]] == ["2.tabular"]
        with open(os.path.join(populated, "datasets_attrs.txt")) as f:
            datasets_attrs = json.load(f)
        assert [(attrs["model_class"], attrs["metadata"]["columns"]) for attrs in datasets_attrs] == [
            ("LibraryDatasetDatasetAssociation", 3),
            ("LibraryDatasetDatasetAssociation", 3),
        ]

    @pytest.mark.skipif(sys.version_info < (3, 15), reason="The metadata process imports lazily from Python 3.15")
    def test_fetched_library_folder_metadata_does_not_import_model(self):
        self._setup_fetched_library_folder()

        self._assert_metadata_set_without_importing_model()

    @pytest.mark.skipif(sys.version_info < (3, 15), reason="The metadata process imports lazily from Python 3.15")
    def test_fetched_collection_metadata_does_not_import_model(self):
        self._setup_fetched_collection()

        self._assert_metadata_set_without_importing_model()

    @pytest.mark.skipif(sys.version_info < (3, 15), reason="The metadata process imports lazily from Python 3.15")
    @pytest.mark.parametrize("metadata_strategy", ["directory", "extended"])
    def test_metadata_does_not_import_model(self, metadata_strategy):
        self._setup_metadata_output(metadata_strategy, "bam", "1.bam")

        self._assert_metadata_set_without_importing_model("out_file1")

    @pytest.mark.skipif(sys.version_info < (3, 15), reason="The metadata process imports lazily from Python 3.15")
    def test_discovered_list_metadata_does_not_import_model(self):
        self._setup_discovered_list()

        self._assert_metadata_set_without_importing_model()
        with open(
            os.path.join(self.job_working_directory, "metadata", "outputs_populated", "collections_attrs.txt")
        ) as f:
            (collection_attrs,) = json.load(f)
        assert len(collection_attrs["collection"]["elements"]) == 2

    @pytest.mark.skipif(sys.version_info < (3, 15), reason="The metadata process imports lazily from Python 3.15")
    def test_discovered_datasets_metadata_does_not_import_model(self):
        self._setup_discovered_outputs()

        self._assert_metadata_set_without_importing_model("sample")

    @pytest.mark.skipif(sys.version_info < (3, 15), reason="The metadata process imports lazily from Python 3.15")
    def test_uploaded_output_metadata_does_not_import_model(self):
        self._setup_uploaded_output()

        self._assert_metadata_set_without_importing_model("out_file1")

    @pytest.mark.skipif(sys.version_info < (3, 15), reason="The metadata process imports lazily from Python 3.15")
    def test_metadata_without_tool_streams_fails_without_importing_model(self):
        self._setup_metadata_output("extended", "tabular", "1.tabular")
        os.remove(os.path.join(self.job_working_directory, "tool_stdout"))

        result = self._run_metadata_with_import_times()
        assert result.returncode != 0
        assert "ToolStreamsNotFoundError: Failed to find tool_stdout or tool_stderr" in result.stderr
        assert not self._imports_model(result)

    def _run_metadata_with_import_times(self):
        return subprocess.run(
            [sys.executable, "-X", "importtime", "metadata/set.py"],
            cwd=self.job_working_directory,
            env={**os.environ, "PYTHONPATH": os.path.abspath("lib")},
            capture_output=True,
            text=True,
        )

    def _imports_model(self, result):
        imported = {
            line.rsplit("|", 1)[-1].strip() for line in result.stderr.splitlines() if line.startswith("import time:")
        }
        return "sqlalchemy" in imported or "galaxy.model" in imported

    def _assert_metadata_set_without_importing_model(self, output_name=None):
        result = self._run_metadata_with_import_times()
        assert result.returncode == 0, result.stderr
        assert not self._imports_model(result)
        if output_name:
            assert self._metadata_result(output_name) == [True, "Metadata has been set successfully"]

    @pytest.mark.parametrize(
        "filename,remote_metadata_directory",
        [
            ("{job}/metadata/metadata_temp_file_index", None),
            ("/remote/job/metadata/metadata_temp_file_index", REMOTE_METADATA_DIRECTORY),
        ],
    )
    def test_load_metadata_copies_temp_file_from_metadata_directory(self, filename, remote_metadata_directory):
        self._write_file(os.path.join(self.job_working_directory, "metadata", "metadata_temp_file_index"), "bam index")
        output_dataset = self._create_output_dataset(extension="bam")

        self._load_bam_index_metadata(
            output_dataset, filename.format(job=self.job_working_directory), remote_metadata_directory
        )

        with open(output_dataset.metadata.bam_index.get_file_name()) as f:
            assert f.read() == "bam index"

    @pytest.mark.parametrize(
        "filename,remote_metadata_directory",
        [
            ("{secret}", None),
            ("{secret}", REMOTE_METADATA_DIRECTORY),
            ("{job}/tool_script.sh", None),
            ("/remote/job/metadata_sibling/secret", REMOTE_METADATA_DIRECTORY),
            ("{job}/metadata/symlink_to_secret", None),
        ],
    )
    def test_load_metadata_rejects_temp_file_outside_metadata_directory(self, filename, remote_metadata_directory):
        secret = os.path.join(self.test_directory, "secret")
        self._write_file(secret, "secret")
        self._write_file(os.path.join(self.job_working_directory, "tool_script.sh"), "secret")
        self._write_file(os.path.join(self.job_working_directory, "metadata_sibling", "secret"), "secret")
        safe_makedirs(os.path.join(self.job_working_directory, "metadata"))
        os.symlink(secret, os.path.join(self.job_working_directory, "metadata", "symlink_to_secret"))
        output_dataset = self._create_output_dataset(extension="bam")

        with pytest.raises(MetadataTempFilePathError):
            self._load_bam_index_metadata(
                output_dataset,
                filename.format(secret=secret, job=self.job_working_directory),
                remote_metadata_directory,
            )

        session = self.app.model.session
        assert not session.scalars(select(model.MetadataFile).filter_by(history_dataset=output_dataset)).all()

    def test_list_discovery_extended(self):
        self._setup_discovered_list()

        assert self._compare_metadata_paths() == []
        with open(
            os.path.join(self.job_working_directory, "metadata", "outputs_populated", "collections_attrs.txt")
        ) as f:
            (collection_attrs,) = json.load(f)
        collection = collection_attrs["collection"]
        assert collection["populated_state"] == "ok"
        assert [element["element_identifier"] for element in collection["elements"]] == ["1", "2"]

    def test_metadata_paths_comparison_reports_collection_element_differences(self):
        self._setup_discovered_list()

        differences = self._compare_metadata_paths(SET_METADATA_WITH_WRONG_ELEMENT_IDENTIFIER)
        assert {difference["name"] for difference in differences} == {
            "outputs_populated/collections_attrs.txt[0]/collection/elements[0]/element_identifier",
            "outputs_populated/collections_attrs.txt[0]/collection/elements[1]/element_identifier",
        }

    @pytest.mark.parametrize("strategy", ["directory", "extended"])
    def test_collection_input_sources(self, strategy):
        self.app.config.metadata_strategy = strategy
        source = UserToolSource.model_validate(
            {
                "class": "GalaxyUserTool",
                "id": "collection_sources",
                "name": "Collection sources",
                "version": "1.0",
                "container": "busybox",
                "shell_command": "true",
                "inputs": [{"name": "input", "type": "data", "format": ["interval"]}],
                "outputs": [
                    {
                        "name": "output",
                        "type": "collection",
                        "collection_type": "list",
                        "format": "txt",
                        "format_source": "input",
                        "metadata_source": "input",
                        "discover_datasets": [
                            {"pattern": "(?P<name>inherited)"},
                            {"pattern": "(?P<name>explicit)", "format": "tabular"},
                            {"pattern": r"(?P<name>captured)\.(?P<ext>txt)", "format": "tabular"},
                        ],
                    }
                ],
            }
        )
        self.tool = create_tool_from_source(self.app, YamlToolSource(source.model_dump(by_alias=True)))
        input_dataset = self._create_output_dataset(extension="interval")
        input_dataset.init_meta()
        input_dataset.metadata.chromCol = 3
        input_dataset.metadata.startCol = 1
        input_dataset.metadata.endCol = 2
        input_dataset.metadata.data_lines = 42
        self._write_output_dataset_contents(input_dataset, "10\t20\tchr1\n")
        self.job.add_input_dataset("input", input_dataset)
        hdca = self._create_output_dataset_collection(
            collection=model.DatasetCollection(collection_type="list", populated=False)
        )
        for filename in ("inherited", "explicit", "captured.txt"):
            self._write_work_dir_file(filename, "10\t20\tchr1\n")
        if strategy == "extended":
            command = self.metadata_command({}, {"output": hdca})
            self._write_job_files()
            self.exec_metadata_command(command)
            populated_path = os.path.join(self.job_working_directory, "metadata", "outputs_populated")
            with open(os.path.join(populated_path, "datasets_attrs.txt")) as f:
                datasets = json.load(f)
            extensions = {dataset["extension"] for dataset in datasets}
            metadata = next(dataset["metadata"] for dataset in datasets if dataset["extension"] == "interval")
        else:
            self.tool.discover_outputs(
                {},
                {"output": hdca},
                NullToolProvidedMetadata(),
                self.tool_working_directory,
                self.job,
                input_ext="interval",
                input_dbkey="?",
                inp_data={"input": input_dataset},
            )
            self.app.model.session.flush()
            assert hdca.collection.populated
            datasets = hdca.collection.dataset_instances
            extensions = {dataset.extension for dataset in datasets}
            metadata = next(dataset.metadata for dataset in datasets if dataset.extension == "interval")
        assert len(datasets) == 3
        assert extensions == {"interval", "tabular", "txt"}
        assert (metadata["chromCol"], metadata["startCol"], metadata["endCol"]) == (3, 1, 2)
        assert metadata["data_lines"] == 1

    def test_extended_metadata_rejects_unprivileged_tool_unnamed_outputs(self):
        self.app.config.metadata_strategy = "extended"
        source_file_name = os.path.join(galaxy_directory(), "test/functional/tools/for_workflows/cat.xml")
        self._init_tool_for_path(source_file_name)
        self.tool.uses_tool_provided_metadata = True
        self.tool.allows_unnamed_outputs = False
        output_dataset = self._create_output_dataset(extension="txt")
        self.app.model.session.commit()
        command = self.metadata_command({"out_file1": output_dataset})
        replacement_name = "replacement.txt"
        self._write_work_dir_file(replacement_name, "replacement")
        self._write_galaxy_json(
            json.dumps(
                {
                    "__unnamed_outputs": [
                        {
                            "destination": {"type": "hdas"},
                            "elements": [{"filename": replacement_name, "name": "replacement"}],
                        }
                    ]
                }
            )
        )
        self._write_output_dataset_contents(output_dataset, "original")
        self._write_job_files()

        self.exec_metadata_command(command)

        self._assert_extended_metadata_security_failure(
            output_dataset, "This tool is not permitted to create unnamed outputs."
        )

    def test_extended_metadata_reports_invalid_unnamed_output(self):
        self.app.config.metadata_strategy = "extended"
        source_file_name = os.path.join(galaxy_directory(), "test/functional/tools/for_workflows/cat.xml")
        self._init_tool_for_path(source_file_name)
        self.tool.uses_tool_provided_metadata = True
        self.tool.allows_unnamed_outputs = True
        output_dataset = self._create_output_dataset(extension="txt")
        self.app.model.session.commit()
        command = self.metadata_command({"out_file1": output_dataset})
        self._write_galaxy_json(
            json.dumps(
                {
                    "__unnamed_outputs": [
                        {
                            "destination": {"type": "hdca"},
                            "elements": [],
                            "name": "missing collection type",
                        }
                    ]
                }
            )
        )
        self._write_output_dataset_contents(output_dataset, "original")
        self._write_job_files()

        self.exec_metadata_command(command)

        jobs_attrs_path = os.path.join(
            self.job_working_directory,
            "metadata",
            "outputs_populated",
            "jobs_attrs.txt",
        )
        with open(jobs_attrs_path) as jobs_attrs_file:
            jobs_attrs = json.load(jobs_attrs_file)
        assert len(jobs_attrs) == 1
        assert jobs_attrs[0]["state"] == model.Job.states.ERROR
        discovery_messages = [
            message for message in jobs_attrs[0]["job_messages"] if message["type"] == "output_discovery"
        ]
        assert len(discovery_messages) == 1
        assert discovery_messages[0]["desc"] == "Failed to collect job outputs: Must specify an HDCA collection_type"

    def test_extended_metadata_rejects_dynamic_tool_spoofing_data_fetch(self):
        self.app.config.metadata_strategy = "extended"
        source_file_name = os.path.join(galaxy_directory(), "test/functional/tools/for_workflows/cat.xml")
        self._init_tool_for_path(source_file_name)
        self.tool.uses_tool_provided_metadata = True
        self.tool.old_id = "__DATA_FETCH__"
        self.tool.dynamic_tool_id = 1
        self.job.tool_id = "__DATA_FETCH__"
        self.job.dynamic_tool_id = 1
        output_dataset = self._create_output_dataset(extension="txt")
        self.app.model.session.commit()
        command = self.metadata_command({"out_file1": output_dataset})
        outside_path = os.path.join(self.test_directory, "outside.txt")
        with open(outside_path, "w") as outside_file:
            outside_file.write("outside")
        self._write_galaxy_json(
            json.dumps(
                {
                    "__unnamed_outputs": [
                        {
                            "destination": {"type": "hdas"},
                            "elements": [
                                {
                                    "filename": outside_path,
                                    "link_data_only": True,
                                    "name": "external link",
                                }
                            ],
                        }
                    ]
                }
            )
        )
        self._write_output_dataset_contents(output_dataset, "original")
        self._write_job_files()

        self.exec_metadata_command(command)

        self._assert_extended_metadata_security_failure(
            output_dataset,
            "This tool is not permitted to collect output files from outside its working directory.",
            metadata_set_successfully=True,
        )

    def test_extended_metadata_rejects_output_symlink_outside_job_directory(self):
        self.app.config.metadata_strategy = "extended"
        output_dataset, false_path = self._setup_output_in_working_directory()
        os.symlink(self._write_outside_file(), false_path)
        command = self.metadata_command({"out_file1": output_dataset}, false_paths={"out_file1": false_path})

        self.exec_metadata_command(command)

        self._assert_extended_metadata_security_failure(
            output_dataset, "Job output refers to a file outside its allowed working directory."
        )
        with open(output_dataset.dataset.get_file_name()) as f:
            assert f.read() == ""

    def test_directory_metadata_rejects_output_symlink_outside_job_directory(self):
        self.app.config.metadata_strategy = "directory"
        output_dataset, false_path = self._setup_output_in_working_directory()
        os.symlink(self._write_outside_file(), false_path)
        command = self.metadata_command({"out_file1": output_dataset}, false_paths={"out_file1": false_path})

        self.exec_metadata_command(command)

        assert self.metadata_compute_strategy
        assert not self.metadata_compute_strategy.external_metadata_set_successfully(
            output_dataset, "out_file1", self.app.model.session, working_directory=self.job_working_directory
        )

    def test_extended_metadata_collects_output_symlink_in_job_directory(self):
        self.app.config.metadata_strategy = "extended"
        output_dataset, false_path = self._setup_output_in_working_directory()
        self._write_work_dir_file("real.txt", "in job directory\n")
        os.symlink("../working/real.txt", false_path)
        command = self.metadata_command({"out_file1": output_dataset}, false_paths={"out_file1": false_path})

        self.exec_metadata_command(command)

        assert self.metadata_compute_strategy
        assert self.metadata_compute_strategy.external_metadata_set_successfully(
            output_dataset, "out_file1", self.app.model.session, working_directory=self.job_working_directory
        )
        with open(output_dataset.dataset.get_file_name()) as f:
            assert f.read() == "in job directory\n"

    @pytest.mark.parametrize("stray_files", [0, 2])
    def test_extended_metadata_from_work_dir_keeps_written_output(self, stray_files):
        output_dataset = self._run_from_work_dir_output(stray_files)

        assert self._exported_dataset_state(output_dataset) == model.Dataset.states.OK
        with open(output_dataset.dataset.get_file_name()) as f:
            assert f.read() == "written to output\n"

    def test_extended_metadata_from_work_dir_single_match(self):
        output_dataset = self._run_from_work_dir_output(1)

        assert self._exported_dataset_state(output_dataset) == model.Dataset.states.OK
        with open(output_dataset.dataset.get_file_name()) as f:
            assert f.read() == "stray 0\n"

    @pytest.mark.parametrize("stray_files", [0, 2])
    def test_extended_metadata_from_work_dir_output_missing(self, stray_files):
        output_dataset = self._run_from_work_dir_output(stray_files, write_output=False)

        assert self._exported_dataset_state(output_dataset) == model.Dataset.states.ERROR

    def test_extended_metadata_from_work_dir_rejects_fallback_symlink_outside_job_directory(self):
        output_dataset = self._run_from_work_dir_output(0, write_output=False, output_link=self._write_outside_file())

        self._assert_extended_metadata_security_failure(
            output_dataset, "Job output refers to a file outside its allowed working directory."
        )
        with open(output_dataset.dataset.get_file_name()) as f:
            assert f.read() != "outside job directory\n"

    def _setup_output_in_working_directory(self):
        source_file_name = os.path.join(galaxy_directory(), "test/functional/tools/for_workflows/cat.xml")
        self._init_tool_for_path(source_file_name)
        output_dataset = self._create_output_dataset(extension="txt")
        self.app.model.session.commit()
        outputs_directory = os.path.join(self.job_working_directory, "outputs")
        os.mkdir(outputs_directory)
        self._write_output_dataset_contents(output_dataset, "")
        self._write_job_files()
        for stream in ("tool_stdout", "tool_stderr"):
            with open(os.path.join(outputs_directory, stream), "w") as f:
                f.write("")
        return output_dataset, os.path.join(outputs_directory, f"dataset_{output_dataset.dataset.uuid}.dat")

    def _write_outside_file(self):
        outside_path = os.path.join(self.test_directory, "outside.txt")
        with open(outside_path, "w") as outside_file:
            outside_file.write("outside job directory\n")
        return outside_path

    def test_extended_metadata_uncollected_output_imports_with_file_size(self):
        output_dataset = self._run_from_work_dir_output(0, write_output=False, stray_outside_link=True)
        assert self._exported_dataset_state(output_dataset) == model.Dataset.states.ERROR

        import_model_store = get_import_model_store_for_directory(
            os.path.join(self.job_working_directory, "metadata", "outputs_populated"),
            app=self.app,
            import_options=ImportOptions(
                allow_dataset_object_edit=True, allow_edit=True, editable_objects=EditableObjects(self.job)
            ),
            user=self.job.user,
            commit=False,
        )
        import_model_store.perform_import(history=self.history, job=self.job)

        assert output_dataset.dataset.state == model.Dataset.states.ERROR
        output_dataset.__strict_check_before_flush__()

    def _run_from_work_dir_output(self, stray_files, write_output=True, output_link=None, stray_outside_link=False):
        self.app.config.metadata_strategy = "extended"
        source_file_name = os.path.join(galaxy_directory(), "test/functional/tools/for_workflows/cat.xml")
        self._init_tool_for_path(source_file_name)
        output_dataset = self._create_output_dataset(extension="txt")
        self.job.add_output_dataset("out_file1", output_dataset)
        self.app.model.session.commit()
        outputs_directory = os.path.join(self.job_working_directory, "outputs")
        output_path = os.path.join(outputs_directory, f"dataset_{output_dataset.dataset.uuid}.dat")
        output_fnames = [
            DatasetPath(
                output_dataset.dataset.id,
                output_dataset.dataset.get_file_name(sync_cache=False),
                false_path=os.path.join(self.tool_working_directory, "stray.*.txt"),
                fallback_path=output_path,
            )
        ]
        command = self.metadata_command({"out_file1": output_dataset}, output_fnames=output_fnames)
        for i in range(stray_files):
            self._write_work_dir_file(f"stray.{i}.txt", f"stray {i}\n")
        if stray_outside_link:
            os.symlink(self._write_outside_file(), os.path.join(self.tool_working_directory, "stray.0.txt"))
        if write_output:
            self._write_file(output_path, "written to output\n")
        if output_link:
            safe_makedirs(outputs_directory)
            os.symlink(output_link, output_path)
        self._write_file(os.path.join(outputs_directory, "tool_stdout"), "")
        self._write_file(os.path.join(outputs_directory, "tool_stderr"), "")
        self._write_job_files()
        self.exec_metadata_command(command)
        return output_dataset

    def _exported_dataset_state(self, output_dataset):
        datasets_attrs_path = os.path.join(
            self.job_working_directory, "metadata", "outputs_populated", "datasets_attrs.txt"
        )
        with open(datasets_attrs_path) as f:
            datasets_attrs = json.load(f)
        (dataset_attrs,) = (attrs for attrs in datasets_attrs if attrs["id"] == output_dataset.id)
        return dataset_attrs["dataset"]["state"]

    def _assert_extended_metadata_security_failure(
        self, output_dataset, expected_message, metadata_set_successfully=False
    ):
        assert self.metadata_compute_strategy
        assert metadata_set_successfully is self.metadata_compute_strategy.external_metadata_set_successfully(
            output_dataset,
            "out_file1",
            self.app.model.session,
            working_directory=self.job_working_directory,
        )
        jobs_attrs_path = os.path.join(
            self.job_working_directory,
            "metadata",
            "outputs_populated",
            "jobs_attrs.txt",
        )
        with open(jobs_attrs_path) as jobs_attrs_file:
            jobs_attrs = json.load(jobs_attrs_file)
        assert len(jobs_attrs) == 1
        assert jobs_attrs[0]["state"] == model.Job.states.ERROR
        security_messages = [
            message for message in jobs_attrs[0]["job_messages"] if message["type"] == "output_collection_security"
        ]
        assert len(security_messages) == 1
        assert security_messages[0]["desc"] == expected_message

    def _create_output_dataset_collection(self, **kwd):
        output_dataset_collection = model.HistoryDatasetCollectionAssociation(**kwd)
        self.history.add_dataset_collection(output_dataset_collection)
        assert output_dataset_collection.collection
        session = self.app.model.session
        session.add(output_dataset_collection)
        session.commit()
        return output_dataset_collection

    def _load_bam_index_metadata(self, output_dataset, filename, remote_metadata_directory):
        self.app.config.metadata_strategy = "directory"
        self.app.model.session.commit()
        metadata_out = {"bam_index": {"__class__": "MetadataTempFile", "filename": filename, "kwds": {}}}
        self._write_file(
            os.path.join(self.job_working_directory, "metadata", "metadata_out_output"), json.dumps(metadata_out)
        )
        get_metadata_compute_strategy(self.app.config, self.job.id).load_metadata(
            output_dataset,
            "output",
            self.app.model.session,
            working_directory=self.job_working_directory,
            remote_metadata_directory=remote_metadata_directory,
        )

    def _setup_metadata_output(self, metadata_strategy, extension, test_data):
        self.app.config.metadata_strategy = metadata_strategy
        source_file_name = os.path.join(galaxy_directory(), "test/functional/tools/for_workflows/cat.xml")
        self._init_tool_for_path(source_file_name)
        output_dataset = self._create_output_dataset(extension=extension)
        shutil.copy(os.path.join(galaxy_directory(), "test-data", test_data), output_dataset.dataset.get_file_name())
        self.app.model.session.commit()
        self.metadata_command({"out_file1": output_dataset})
        self._write_job_files()

    def _setup_new_primary_dataset(self):
        """Set up a job that lists a new dataset in its galaxy.json, whose metadata Galaxy reads from there."""
        self.app.config.metadata_strategy = "directory"
        source_file_name = os.path.join(galaxy_directory(), "test/functional/tools/for_workflows/cat.xml")
        self._init_tool_for_path(source_file_name)
        self.tool.uses_tool_provided_metadata = True
        output_dataset = self._create_output_dataset(extension="tabular")
        self._write_output_dataset_contents(output_dataset, "1\t2\t3\n")
        self.app.model.session.commit()
        self.metadata_command({"out_file1": output_dataset})
        self._write_work_dir_file("new.tabular", "1\t2\n3\t4\n")
        self._write_galaxy_json(
            json.dumps({"type": "new_primary_dataset", "filename": "new.tabular", "ext": "tabular"})
        )
        self._write_job_files()

    def _setup_composite_output(self):
        """Set up a job whose output is a composite dataset, whose files are its extra files."""
        self.app.config.metadata_strategy = "extended"
        # The registry the tests load by default has no composite datatypes.
        self.app.datatypes_registry = example_datatype_registry_for_sample()
        source_file_name = os.path.join(galaxy_directory(), "test/functional/tools/for_workflows/cat.xml")
        self._init_tool_for_path(source_file_name)
        output_dataset = self._create_output_dataset(extension="velvet")
        self._write_output_dataset_contents(output_dataset, "<html></html>\n")
        # Setting the metadata of a velvet dataset rewrites its primary file from them.
        extra_files = {
            "Sequences": ">read1\tACGT\n",
            "Roadmaps": "1\t1\t21\t1\n",
            "Log": "velveth /tmp/velvet 21 -shortPaired -fasta reads.fa\n",
        }
        for name, contents in extra_files.items():
            self._write_file(os.path.join(output_dataset.extra_files_path, name), contents)
        self.app.model.session.commit()
        self.metadata_command({"out_file1": output_dataset})
        self._write_job_files()

    def _setup_discovered_list(self):
        """Set up a job whose output list discovers its elements in the files the job wrote."""
        self.app.config.metadata_strategy = "extended"
        source_file_name = os.path.join(galaxy_directory(), "test/functional/tools/collection_split_on_column.xml")
        self._init_tool_for_path(source_file_name)
        collection = model.DatasetCollection(populated=False)
        collection.collection_type = "list"
        output_dataset_collection = self._create_output_dataset_collection(
            collection=collection,
        )
        assert output_dataset_collection.collection
        self.metadata_command({}, {"split_output": output_dataset_collection})
        # The tool writes them to the directory its output discovers them in.
        self._write_work_dir_file("outputs/1.tabular", "1\n2\n3")
        self._write_work_dir_file("outputs/2.tabular", "4\n5\n6")
        self._write_job_files()

    def _setup_discovered_outputs(self):
        """Set up a job whose output discovers the files it wrote, the first of which becomes the output."""
        self.app.config.metadata_strategy = "extended"
        source_file_name = os.path.join(galaxy_directory(), "test/functional/tools/multi_output_assign_primary.xml")
        self._init_tool_for_path(source_file_name)
        other = self._create_output_dataset(extension="txt")
        sample = self._create_output_dataset(extension="tabular")
        self.app.model.session.commit()
        self.metadata_command({"other": other, "sample": sample})
        self._write_output_dataset_contents(other, "other\n")
        for designation, contents in (("sample1", "1\t2\n"), ("sample2", "2\t3\n3\t4\n"), ("sample3", "3\n")):
            self._write_work_dir_file(f"{designation}.report.tsv", contents)
        self._write_job_files()

    def _setup_uploaded_output(self, metadata_strategy="extended"):
        """Set up a job that lists the file it fetched for its output in its galaxy.json, as a data fetch job does."""
        self.app.config.metadata_strategy = metadata_strategy
        source_file_name = os.path.join(galaxy_directory(), "test/functional/tools/for_workflows/cat.xml")
        self._init_tool_for_path(source_file_name)
        self.tool.uses_tool_provided_metadata = True
        self.tool.allows_unnamed_outputs = True
        output_dataset = self._create_output_dataset(extension="auto")
        self.app.model.session.commit()
        self.metadata_command({"out_file1": output_dataset})
        shutil.copy(os.path.join(galaxy_directory(), "test-data", "1.tabular"), self.tool_working_directory)
        element = {
            "name": "1.tabular",
            "ext": "tabular",
            "dbkey": "hg19",
            "info": "uploaded tabular file",
            "state": "ok",
            "filename": "1.tabular",
            "object_id": output_dataset.id,
            "sources": [{"source_uri": "https://example.org/1.tabular", "transform": [{"action": "to_posix_lines"}]}],
            "hashes": [{"hash_function": "MD5", "hash_value": "e8c4b3a1f0d2c5b6a7e8f9a0b1c2d3e4"}],
        }
        self._write_galaxy_json(
            json.dumps({"__unnamed_outputs": [{"destination": {"type": "hdas"}, "elements": [element]}]})
        )
        self._write_job_files()

    def _setup_fetched_collection(self):
        """Set up a job that lists the files it fetched for its output collection in its galaxy.json."""
        self.app.config.metadata_strategy = "extended"
        source_file_name = os.path.join(galaxy_directory(), "test/functional/tools/for_workflows/cat.xml")
        self._init_tool_for_path(source_file_name)
        self.tool.uses_tool_provided_metadata = True
        self.tool.allows_unnamed_outputs = True
        collection = model.DatasetCollection(collection_type="paired", populated=False)
        output_collection = self._create_output_dataset_collection(collection=collection, name="pair")
        self.metadata_command({}, {"output0": output_collection})
        elements = []
        for identifier, filename in (("forward", "1.tabular"), ("reverse", "2.tabular")):
            shutil.copy(os.path.join(galaxy_directory(), "test-data", filename), self.tool_working_directory)
            elements.append({"name": identifier, "ext": "tabular", "dbkey": "hg19", "filename": filename})
        destination = {"type": "hdca", "object_id": output_collection.id}
        self._write_galaxy_json(
            json.dumps(
                {"__unnamed_outputs": [{"destination": destination, "collection_type": "paired", "elements": elements}]}
            )
        )
        self._write_job_files()

    def _setup_fetched_library_folder(self):
        """Set up a job that lists the files it fetched for a library folder, and a folder in it, in its galaxy.json."""
        self.app.config.metadata_strategy = "extended"
        source_file_name = os.path.join(galaxy_directory(), "test/functional/tools/for_workflows/cat.xml")
        self._init_tool_for_path(source_file_name)
        self.tool.uses_tool_provided_metadata = True
        self.tool.allows_unnamed_outputs = True
        self.metadata_command({})
        elements = []
        for filename in ("1.tabular", "2.tabular"):
            shutil.copy(os.path.join(galaxy_directory(), "test-data", filename), self.tool_working_directory)
            elements.append({"name": filename, "ext": "tabular", "dbkey": "hg19", "filename": filename})
        nested_folder = {"name": "nested", "description": "a nested folder", "elements": [elements[1]]}
        destination = {"type": "library_folder", "library_folder_id": 1}
        self._write_galaxy_json(
            json.dumps({"__unnamed_outputs": [{"destination": destination, "elements": [elements[0], nested_folder]}]})
        )
        self._write_job_files()

    def _run_in_job_directory(self, args, **environ):
        env = {**os.environ, "PYTHONPATH": os.path.abspath("lib"), **environ}
        return subprocess.run(args, cwd=self.job_working_directory, env=env).returncode

    def _compare_metadata_paths(self, args=None):
        """Set metadata with and without the model, and return where the results differ."""
        args = args or [sys.executable, "metadata/set.py"]
        assert self._run_in_job_directory(args, GALAXY_SET_METADATA_COMPARE_PATHS="1") == 0
        # Only written if metadata could be set without the model.
        with open(os.path.join(self.job_working_directory, "metadata", COMPARISON_FILENAME)) as f:
            return json.load(f)["differences"]

    def _metadata_result(self, output_name):
        with open(os.path.join(self.job_working_directory, "metadata", f"metadata_results_{output_name}")) as f:
            return json.load(f)

    def _write_file(self, path, contents):
        safe_makedirs(os.path.dirname(path))
        with open(path, "w") as f:
            f.write(contents)

    def _create_output_dataset(self, **kwd):
        output_dataset = model.HistoryDatasetAssociation(
            sa_session=self.app.model.session, create_dataset=True, flush=True, **kwd
        )
        self.history.add_dataset(output_dataset)
        ObjectStorePopulator(self.app, user=self.job.user).set_object_store_id(output_dataset)
        return output_dataset

    def _write_work_dir_file(self, filename, contents):
        self._write_file(os.path.join(self.tool_working_directory, filename), contents)

    def _write_output_dataset_contents(self, output_dataset, contents):
        with open(output_dataset.dataset.get_file_name(), "w") as f:
            f.write(contents)

    def _write_galaxy_json(self, contents):
        job_metadata = os.path.join(self.tool_working_directory, self.tool.provided_metadata_file)
        with open(job_metadata, "w") as f:
            f.write(contents)

    def _write_job_files(self, stdout="tool stdout", stderr="tool stderr"):
        with open(os.path.join(self.job_working_directory, "tool_script.sh"), "w") as f:
            f.write("echo hi")
        with open(os.path.join(self.job_working_directory, "tool_stdout"), "w") as f:
            f.write(stdout)
        with open(os.path.join(self.job_working_directory, "tool_stderr"), "w") as f:
            f.write(stderr)

    def metadata_command(self, output_datasets, output_collections=None, false_paths=None, output_fnames=None):
        output_collections = output_collections or {}
        false_paths = false_paths or {}
        metadata_compute_strategy = get_metadata_compute_strategy(self.app.config, self.job.id)
        self.metadata_compute_strategy = metadata_compute_strategy

        exec_dir = None
        dataset_files_path = model.Dataset.file_path
        config_root = self.app.config.root
        config_file = None
        datatypes_config = os.path.join(self.job_working_directory, "metadata", "registry.xml")
        safe_makedirs(os.path.join(self.job_working_directory, "metadata"))
        self.app.datatypes_registry.to_xml_file(path=datatypes_config)
        job_metadata = os.path.join(self.tool_working_directory, self.tool.provided_metadata_file)
        output_fnames = output_fnames or [
            DatasetPath(o.dataset.id, o.dataset.get_file_name(sync_cache=False), false_paths.get(name))
            for name, o in output_datasets.items()
        ]
        command = metadata_compute_strategy.setup_external_metadata(
            output_datasets,
            output_collections,
            self.app.model.session,
            uses_tool_provided_metadata=self.tool.uses_tool_provided_metadata,
            allows_unnamed_outputs=self.tool.allows_unnamed_outputs,
            allows_external_output_paths=self.tool.allows_external_output_paths,
            exec_dir=exec_dir,
            tmp_dir=self.job_working_directory,  # set in jobs/runners.py - better if was default.
            dataset_files_path=dataset_files_path,
            config_root=config_root,
            config_file=config_file,
            datatypes_config=datatypes_config,
            job_metadata=job_metadata,
            output_fnames=output_fnames,
            tool=self.tool,
            job=self.job,
            object_store_conf=self.app.object_store.to_dict(),
            max_metadata_value_size=10000,
        )
        return command

    def exec_metadata_command(self, command):
        with (
            open(self.stdout_path, "wb") as stdout_file,
            open(self.stderr_path, "wb") as stderr_file,
        ):
            _environ = os.environ.copy()
            _environ["PYTHONPATH"] = os.path.abspath("lib")
            proc = subprocess.Popen(
                args=command,
                shell=True,
                cwd=self.job_working_directory,
                env=_environ,
                stdout=stdout_file,
                stderr=stderr_file,
            )
            ret = proc.wait()
        self.print_command_output()
        assert ret == 0
        return ret

    def print_command_output(self):
        print(">unit test of external metadata setting (command standard output)")
        print(open(self.stdout_path).read())
        print(">unit test of external metadata setting (command standard error)")
        print(open(self.stderr_path).read())

    @property
    def stdout_path(self):
        return os.path.join(self.test_directory, "stdout")

    @property
    def stderr_path(self):
        return os.path.join(self.test_directory, "stderr")
