"""Set the metadata of tool test jobs with and without the model, and check that the results agree.

The metadata process of each job runs with ``GALAXY_SET_METADATA_COMPARE_PATHS=1``, see
:mod:`galaxy.metadata.compare_paths`. It writes the comparison to the job's metadata directory
for every job whose metadata it can set without the model.
"""

import json
import os
from typing import Any

import pytest

from galaxy.metadata.compare_paths import COMPARISON_FILENAME
from galaxy_test.driver import integration_util
from .test_extended_metadata import TEST_TOOL_IDS


class MetadataPathsComparisonInstance(integration_util.IntegrationInstance):
    framework_tool_and_types = True
    metadata_strategy = "directory"
    jobs_directory: str

    @classmethod
    def handle_galaxy_config_kwds(cls, config):
        super().handle_galaxy_config_kwds(config)
        config["metadata_strategy"] = cls.metadata_strategy
        # Without the model, metadata files have no id to store them by.
        config["object_store_store_by"] = "uuid"
        config["retry_metadata_internally"] = False
        config["cleanup_job"] = "never"
        cls.jobs_directory = cls._test_driver.mkdtemp()
        config["jobs_directory"] = cls.jobs_directory
        config["job_config"] = {
            "runners": {"local": {"load": "galaxy.jobs.runners.local:LocalJobRunner"}},
            "execution": {
                "default": "local",
                "environments": {
                    "local": {
                        "runner": "local",
                        "env": [{"name": "GALAXY_SET_METADATA_COMPARE_PATHS", "value": "1"}],
                    }
                },
            },
        }

    def comparisons(self) -> dict[str, list[dict[str, Any]]]:
        """Return the differences each compared job found, by the path of its comparison."""
        comparisons = {}
        for directory, _, files in os.walk(self.jobs_directory):
            if COMPARISON_FILENAME in files:
                path = os.path.join(directory, COMPARISON_FILENAME)
                with open(path) as f:
                    comparisons[path] = json.load(f)["differences"]
        return comparisons

    def run_tool_test_comparing_paths(self, tool_id: str) -> dict[str, list[dict[str, Any]]]:
        """Run the tests of the tool and return the comparisons of the jobs they ran."""
        compared_before = set(self.comparisons())
        self._run_tool_test(tool_id)
        comparisons = {
            path: differences for path, differences in self.comparisons().items() if path not in compared_before
        }
        differences = {path: differences for path, differences in comparisons.items() if differences}
        assert not differences, json.dumps(differences, indent=1)
        return comparisons


instance = integration_util.integration_module_instance(MetadataPathsComparisonInstance)


def test_jobs_are_compared(instance: MetadataPathsComparisonInstance):
    # The tool's job sets metadata without the model, a bam index included.
    assert instance.run_tool_test_comparing_paths("metadata_bam")


@pytest.mark.parametrize("tool_id", TEST_TOOL_IDS)
def test_tools(instance: MetadataPathsComparisonInstance, tool_id: str):
    instance.run_tool_test_comparing_paths(tool_id)
