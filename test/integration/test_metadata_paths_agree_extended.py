"""Set extended metadata of tool test jobs with and without the model, and check that the results agree."""

from galaxy_test.driver import integration_util
from .test_metadata_paths_agree import (  # noqa: F401 - the tests run on this module's instance
    MetadataPathsComparisonInstance,
    test_jobs_are_compared,
    test_tools,
)


class ExtendedMetadataPathsComparisonInstance(MetadataPathsComparisonInstance):
    metadata_strategy = "extended"


instance = integration_util.integration_module_instance(ExtendedMetadataPathsComparisonInstance)
