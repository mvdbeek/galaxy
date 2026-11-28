"""Embedded Pulsar jobs whose metadata is set by a celery task in Galaxy (``directory_celery``)."""

import os
import threading
from collections.abc import Iterator
from contextlib import contextmanager
from typing import Any
from unittest.mock import patch

from galaxy.celery import tasks as celery_tasks
from galaxy.metadata.set_metadata import set_metadata_portable
from galaxy.util.wait import wait_on
from galaxy_test.base.populators import DatasetPopulator
from galaxy_test.driver import integration_util

JOB_CONFIG = {
    "runners": {
        "local": {"load": "galaxy.jobs.runners.local:LocalJobRunner"},
        "pulsar_embed": {
            "load": "galaxy.jobs.runners.pulsar:PulsarEmbeddedJobRunner",
            # A single worker thread, so a worker waiting on metadata would leave none to submit jobs.
            "workers": 1,
            "pulsar_app_config": {
                "tool_dependency_dir": "none",
                "conda_auto_init": False,
                "conda_auto_install": False,
            },
        },
    },
    "execution": {
        "default": "pulsar_embed",
        "environments": {
            "local": {"runner": "local"},
            "pulsar_embed": {"runner": "pulsar_embed", "remote_metadata": False},
        },
    },
    "tools": [{"id": "__DATA_FETCH__", "environment": "local"}],
}

HOLD_TIMEOUT = 120


class MetadataTaskHold:
    """Stand-in for ``abort_when_job_stops`` that holds ``set_job_metadata`` in the celery worker."""

    def __init__(self, fail: bool = False) -> None:
        self.fail = fail
        self.held = threading.Event()
        self.release = threading.Event()
        self.job_ids: list[int] = []
        self._abort_when_job_stops = celery_tasks.abort_when_job_stops

    def __call__(self, function, session, job_id: int, **kwargs) -> Any:
        if function is not set_metadata_portable:
            return self._abort_when_job_stops(function, session=session, job_id=job_id, **kwargs)
        self.job_ids.append(job_id)
        self.held.set()
        assert self.release.wait(HOLD_TIMEOUT), "metadata task was never released"
        if self.fail:
            raise RuntimeError("metadata task failed for the test")
        return self._abort_when_job_stops(function, session=session, job_id=job_id, **kwargs)


class TestEmbeddedPulsarCeleryMetadata(integration_util.IntegrationTestCase):
    framework_tool_and_types = True
    dataset_populator: DatasetPopulator

    def setUp(self) -> None:
        super().setUp()
        self.dataset_populator = DatasetPopulator(self.galaxy_interactor)

    @classmethod
    def handle_galaxy_config_kwds(cls, config):
        super().handle_galaxy_config_kwds(config)
        config["job_config"] = JOB_CONFIG
        config["metadata_strategy"] = "directory_celery"
        config["retry_metadata_internally"] = False

    def test_waiting_for_metadata_does_not_block_other_jobs(self, history_id: str) -> None:
        with self._metadata_tasks(MetadataTaskHold()) as hold:
            first_job_id = self._run_create_2(history_id)
            assert hold.held.wait(HOLD_TIMEOUT)
            second_job_id = self._run_create_2(history_id)
            # The second job can only get this far if a worker thread submitted and finished it.
            self._wait_for_job_state(second_job_id, "finishing")
            assert self._job_state(first_job_id) == "finishing"
            hold.release.set()
            self.dataset_populator.wait_for_job(first_job_id, assert_ok=True)
            self.dataset_populator.wait_for_job(second_job_id, assert_ok=True)
        assert hold.job_ids == [self._decode_id(first_job_id), self._decode_id(second_job_id)]
        assert self._output_states(history_id, first_job_id) == ["ok", "ok"]
        assert self._output_states(history_id, second_job_id) == ["ok", "ok"]

    def test_failed_metadata_task_finishes_job(self, history_id: str) -> None:
        hold = MetadataTaskHold(fail=True)
        hold.release.set()
        with self._metadata_tasks(hold):
            job_id = self._run_create_2(history_id)
            self.dataset_populator.wait_for_job(job_id)
        assert hold.job_ids == [self._decode_id(job_id)]
        assert self._output_states(history_id, job_id) == ["failed_metadata", "failed_metadata"]

    def test_repeated_metadata_task_for_finished_job_does_nothing(self, history_id: str) -> None:
        # A task sent before a handler restart, for a job the restarted handler has finished since.
        hold = MetadataTaskHold()
        hold.release.set()
        with self._metadata_tasks(hold):
            job_id = self._run_create_2(history_id)
            self.dataset_populator.wait_for_job(job_id, assert_ok=True)
            celery_tasks.set_job_metadata.delay(
                # Cleaned up with the finished job.
                tool_job_working_directory=os.path.join(self._tempdir, "removed_job_working_directory"),
                job_id=self._decode_id(job_id),
                extended_metadata_collection=False,
            ).get(timeout=HOLD_TIMEOUT)
        assert hold.job_ids == [self._decode_id(job_id)]

    @contextmanager
    def _metadata_tasks(self, hold: MetadataTaskHold) -> Iterator[MetadataTaskHold]:
        with patch.object(celery_tasks, "abort_when_job_stops", hold):
            try:
                yield hold
            finally:
                # Let a held task go, so it doesn't block the celery worker for later tests.
                hold.release.set()

    def _run_create_2(self, history_id: str) -> str:
        return self.dataset_populator.run_tool("create_2", {}, history_id)["jobs"][0]["id"]

    def _output_states(self, history_id: str, job_id: str) -> list[str]:
        return [
            self.dataset_populator.get_history_dataset_details(
                history_id, dataset_id=output["dataset"]["id"], assert_ok=False
            )["state"]
            for output in self.dataset_populator.job_outputs(job_id)
        ]

    def _job_state(self, job_id: str) -> str:
        return self.dataset_populator.get_job_details(job_id).json()["state"]

    def _wait_for_job_state(self, job_id: str, state: str) -> None:
        wait_on(lambda: True if self._job_state(job_id) == state else None, f"job state {state}", timeout=60)
