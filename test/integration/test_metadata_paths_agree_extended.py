"""Set extended metadata of tool test jobs with and without the model, and check that the results agree."""

import pytest

from galaxy_test.driver import integration_util
from .test_extended_metadata import TEST_TOOL_IDS
from .test_metadata_paths_agree import MetadataPathsComparisonInstance


class ExtendedMetadataPathsComparisonInstance(MetadataPathsComparisonInstance):
    metadata_strategy = "extended"


instance = integration_util.integration_module_instance(ExtendedMetadataPathsComparisonInstance)


def test_jobs_are_compared(instance: ExtendedMetadataPathsComparisonInstance):
    assert instance.run_tool_test_comparing_paths("metadata_bam")


@pytest.mark.parametrize("tool_id", TEST_TOOL_IDS)
def test_tools(instance: ExtendedMetadataPathsComparisonInstance, tool_id: str):
    instance.run_tool_test_comparing_paths(tool_id)
