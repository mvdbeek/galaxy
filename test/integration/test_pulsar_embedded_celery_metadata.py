"""Embedded Pulsar jobs whose metadata is set by a celery task in Galaxy (``directory_celery``)."""

import os
import signal
import time
from collections.abc import Iterator
from contextlib import contextmanager
from functools import partial
from pathlib import Path
from typing import Any
from unittest.mock import patch
from uuid import uuid4

from galaxy.celery import (
    running_metadata_futures,
    tasks as celery_tasks,
    worker_stopping,
)
from galaxy.jobs.handler import JobHandler
from galaxy.metadata.run import (
    MetadataRun,
    PROCESS_DIED_MESSAGE,
    read_run,
    run_job_metadata,
    RunOutcome,
    TIME_LIMIT_MESSAGE,
)
from galaxy.metadata.set_metadata import set_metadata_portable
from galaxy.model import Job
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

WAIT_TIMEOUT = 120
TIME_LIMIT = 3


def controlled_run_job_metadata(control_directory: str, behaviour: str, **kwargs: Any) -> RunOutcome:
    """Stand-in for ``run_job_metadata`` in the celery worker's fork pool.

    Records each computation, and each delivery that returned, as a file in
    ``control_directory``. Holds a computation until the ``release`` file exists, fails it, or
    ends its process, depending on ``behaviour``.
    """
    control = Path(control_directory)

    def compute(**compute_kwargs: Any) -> None:
        (control / f"computing_{kwargs['job_id']}_{uuid4().hex}").touch()
        if behaviour == "hold":
            deadline = time.monotonic() + WAIT_TIMEOUT
            while not (control / "release").exists():
                assert time.monotonic() < deadline, "metadata computation was never released"
                time.sleep(0.1)
        elif behaviour == "raise":
            raise RuntimeError("metadata failed for the test")
        elif behaviour == "kill":
            os.kill(os.getpid(), signal.SIGKILL)
        elif behaviour == "sleep":
            time.sleep(WAIT_TIMEOUT)
        set_metadata_portable(**compute_kwargs)

    outcome = run_job_metadata(compute=compute, **kwargs)
    (control / f"returned_{kwargs['job_id']}_{uuid4().hex}").touch()
    return outcome


class MetadataComputations:
    def __init__(self, control_directory: Path) -> None:
        self._control_directory = control_directory

    def started(self, job_id: int) -> int:
        return len(list(self._control_directory.glob(f"computing_{job_id}_*")))

    def returned(self, job_id: int) -> int:
        return len(list(self._control_directory.glob(f"returned_{job_id}_*")))

    def wait_for_start(self, job_id: int) -> None:
        wait_on(lambda: self.started(job_id) or None, "metadata computation to start", timeout=WAIT_TIMEOUT)

    def release(self) -> None:
        (self._control_directory / "release").touch()


class EmbeddedPulsarCeleryMetadataTestCase(integration_util.IntegrationTestCase):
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
        # Keeps the run file for the tests to read.
        config["cleanup_job"] = "never"

    @contextmanager
    def _metadata_computations(self, behaviour: str) -> Iterator[MetadataComputations]:
        control_directory = Path(self._tempdir) / f"metadata_control_{uuid4().hex}"
        control_directory.mkdir()
        computations = MetadataComputations(control_directory)
        stand_in = partial(controlled_run_job_metadata, str(control_directory), behaviour)
        with patch.object(celery_tasks, "run_job_metadata", stand_in):
            try:
                yield computations
            finally:
                # Let a held computation go, so it doesn't occupy the fork pool for later tests.
                computations.release()

    def _run_create_2(self, history_id: str) -> str:
        return self.dataset_populator.run_tool("create_2", {}, history_id)["jobs"][0]["id"]

    def _outputs(self, history_id: str, job_id: str) -> list[dict[str, Any]]:
        return [
            self.dataset_populator.get_history_dataset_details(
                history_id, dataset_id=output["dataset"]["id"], assert_ok=False
            )
            for output in self.dataset_populator.job_outputs(job_id)
        ]

    def _output_states(self, history_id: str, job_id: str) -> list[str]:
        return [output["state"] for output in self._outputs(history_id, job_id)]

    def _job_state(self, job_id: str) -> str:
        return self.dataset_populator.get_job_details(job_id).json()["state"]

    def _wait_for_job_state(self, job_id: str, state: str) -> None:
        wait_on(lambda: True if self._job_state(job_id) == state else None, f"job state {state}", timeout=60)

    def _job_directory(self, job_id: str) -> str:
        (job_directory,) = Path(self._app.config.jobs_directory).glob(f"**/{self._decode_id(job_id)}/metadata")
        return str(job_directory.parent)

    def _metadata_run(self, job_id: str) -> MetadataRun:
        run = read_run(self._job_directory(job_id))
        assert run
        return run


class TestEmbeddedPulsarCeleryMetadata(EmbeddedPulsarCeleryMetadataTestCase):
    def test_waiting_for_metadata_does_not_block_other_jobs(self, history_id: str) -> None:
        with self._metadata_computations("hold") as computations:
            first_job_id = self._run_create_2(history_id)
            computations.wait_for_start(self._decode_id(first_job_id))
            second_job_id = self._run_create_2(history_id)
            # The second job can only get this far if a worker thread submitted and finished it.
            self._wait_for_job_state(second_job_id, "finishing")
            assert self._job_state(first_job_id) == "finishing"
            computations.release()
            self.dataset_populator.wait_for_job(first_job_id, assert_ok=True)
            self.dataset_populator.wait_for_job(second_job_id, assert_ok=True)
        for job_id in (first_job_id, second_job_id):
            assert self._output_states(history_id, job_id) == ["ok", "ok"]
            assert self._metadata_run(job_id).state == "succeeded"

    def test_failed_metadata_run_finishes_job(self, history_id: str) -> None:
        with self._metadata_computations("raise"):
            job_id = self._run_create_2(history_id)
            self.dataset_populator.wait_for_job(job_id)
        outputs = self._outputs(history_id, job_id)
        assert [output["state"] for output in outputs] == ["failed_metadata", "failed_metadata"]
        assert outputs[0]["misc_info"] == "Setting metadata for this job's outputs failed: metadata failed for the test"

    def test_killed_metadata_process_fails_metadata_without_retrying_in_galaxy(self, history_id: str) -> None:
        with self._metadata_computations("kill") as computations:
            job_id = self._run_create_2(history_id)
            self.dataset_populator.wait_for_job(job_id)
            assert computations.started(self._decode_id(job_id)) == 1
        outputs = self._outputs(history_id, job_id)
        assert [output["state"] for output in outputs] == ["failed_metadata", "failed_metadata"]
        assert outputs[0]["misc_info"] == PROCESS_DIED_MESSAGE
        assert "SIGKILL" in (self._metadata_run(job_id).admin_detail or "")

    def test_second_task_for_finished_run_computes_nothing(self, history_id: str) -> None:
        with self._metadata_computations("run") as computations:
            job_id = self._run_create_2(history_id)
            self.dataset_populator.wait_for_job(job_id, assert_ok=True)
            decoded_job_id = self._decode_id(job_id)
            celery_tasks.set_job_metadata_run.delay(
                run_id=self._metadata_run(job_id).id,
                job_id=decoded_job_id,
                tool_job_working_directory=self._job_directory(job_id),
                extended_metadata_collection=False,
            )
            wait_on(
                lambda: computations.returned(decoded_job_id) == 2 or None,
                "second delivery of the metadata run",
                timeout=WAIT_TIMEOUT,
            )
            assert computations.started(decoded_job_id) == 1
        assert self._output_states(history_id, job_id) == ["ok", "ok"]

    def test_handler_restart_waits_for_the_running_metadata_run(self, history_id: str) -> None:
        with self._metadata_computations("hold") as computations:
            job_id = self._run_create_2(history_id)
            decoded_job_id = self._decode_id(job_id)
            computations.wait_for_start(decoded_job_id)
            # What a restarted handler does for a job it finds in the finishing state.
            job_handler = self._app.job_manager.job_handler
            assert isinstance(job_handler, JobHandler)
            runner = job_handler.dispatcher.job_runners["pulsar_embed"]
            with runner._waiting_for_metadata_lock:
                runner._waiting_for_metadata.clear()
            session = self._app.model.context
            job = session.get(Job, decoded_job_id)
            assert job
            job_handler.dispatcher.recover(job, job_handler.job_queue.job_wrapper(job))
            session.remove()
            wait_on(
                lambda: decoded_job_id in runner._waiting_for_metadata or None,
                "recovered job to wait for its metadata run",
                timeout=WAIT_TIMEOUT,
            )
            computations.release()
            self.dataset_populator.wait_for_job(job_id, assert_ok=True)
            assert computations.started(decoded_job_id) == 1
        assert self._output_states(history_id, job_id) == ["ok", "ok"]
        assert self._metadata_run(job_id).state == "succeeded"

    def test_stopping_celery_worker_hands_the_metadata_run_back(self, history_id: str) -> None:
        with self._metadata_computations("hold") as computations:
            job_id = self._run_create_2(history_id)
            decoded_job_id = self._decode_id(job_id)
            computations.wait_for_start(decoded_job_id)
            # What the worker does when it starts to shut down, short of stopping the fork pool.
            worker_stopping.set()
            try:
                for future in list(running_metadata_futures.values()):
                    future.cancel()
                wait_on(
                    lambda: self._metadata_run(job_id).state == "queued" or None,
                    "metadata run to be handed back",
                    timeout=WAIT_TIMEOUT,
                )
                computations.release()
            finally:
                # Stands for the worker that takes the task after this one has stopped.
                worker_stopping.clear()
            self.dataset_populator.wait_for_job(job_id, assert_ok=True)
            assert computations.started(decoded_job_id) == 2
        assert self._output_states(history_id, job_id) == ["ok", "ok"]
        run = self._metadata_run(job_id)
        assert run.state == "succeeded"
        assert run.interruptions == 0


class TestEmbeddedPulsarCeleryMetadataTimeLimit(EmbeddedPulsarCeleryMetadataTestCase):
    @classmethod
    def handle_galaxy_config_kwds(cls, config):
        super().handle_galaxy_config_kwds(config)
        config["metadata_compute_time_limit"] = TIME_LIMIT

    def test_metadata_computation_over_time_limit_fails_metadata(self, history_id: str) -> None:
        with self._metadata_computations("sleep"):
            job_id = self._run_create_2(history_id)
            self.dataset_populator.wait_for_job(job_id)
        outputs = self._outputs(history_id, job_id)
        assert [output["state"] for output in outputs] == ["failed_metadata", "failed_metadata"]
        assert outputs[0]["misc_info"] == TIME_LIMIT_MESSAGE.format(limit=TIME_LIMIT)
