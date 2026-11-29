import os
import signal
import threading
from collections.abc import Callable
from typing import Any

import pytest
from sqlalchemy import select
from sqlalchemy.orm import Session

from galaxy.metadata.run import (
    INTERRUPTED_MESSAGE,
    JOB_ENDED_MESSAGE,
    job_lock,
    PROCESS_DIED_MESSAGE,
    record_dead_process,
    requeue_run,
    run_job_metadata,
    RunOutcome,
    TIME_LIMIT_MESSAGE,
)
from galaxy.model import (
    Job,
    JobMetadataRun,
    mapping,
)

states = JobMetadataRun.states


class Compute:
    def __init__(self, error: Exception | None = None) -> None:
        self.error = error
        self.calls: list[dict[str, Any]] = []

    def __call__(self, **kwargs: Any) -> None:
        self.calls.append(kwargs)
        if self.error:
            raise self.error


class MetadataRuns:
    def __init__(self, database_connection: str, job_directory: str) -> None:
        self.database_connection = database_connection
        self.job_directory = job_directory
        self.model = mapping.init(job_directory, database_connection, create_tables=True)

    def session(self) -> Session:
        return self.model.new_session()

    def create(self, state: str = states.QUEUED, job_state: str = Job.states.RUNNING, **values: Any) -> JobMetadataRun:
        with self.session() as session:
            job = Job()
            job.state = job_state
            session.add(job)
            session.flush()
            run = JobMetadataRun(job_id=job.id, state=state, **values)
            session.add(run)
            session.commit()
            session.refresh(run)
            session.expunge(run)
            return run

    def get(self, run: JobMetadataRun) -> JobMetadataRun:
        with self.session() as session:
            return session.execute(select(JobMetadataRun).where(JobMetadataRun.id == run.id)).scalar_one()

    def run(
        self, run: JobMetadataRun, compute: Callable[..., Any], attempt: str = "attempt", **kwargs: Any
    ) -> RunOutcome:
        return run_job_metadata(
            database_connection=self.database_connection,
            run_id=run.id,
            job_id=run.job_id,
            attempt=attempt,
            tool_job_working_directory=self.job_directory,
            extended_metadata_collection=False,
            compute=compute,
            **kwargs,
        )


@pytest.fixture
def runs(tmp_path) -> MetadataRuns:
    # GALAXY_TEST_DBURI points these tests at PostgreSQL, where the job lock is an advisory lock.
    database_connection = os.environ.get("GALAXY_TEST_DBURI") or f"sqlite:///{tmp_path}/galaxy.sqlite"
    (tmp_path / "metadata").mkdir()
    return MetadataRuns(database_connection, str(tmp_path))


def test_run_succeeds(runs: MetadataRuns) -> None:
    run = runs.create()
    compute = Compute()
    assert runs.run(run, compute) == RunOutcome.SUCCEEDED
    assert compute.calls == [{"tool_job_working_directory": runs.job_directory, "extended_metadata_collection": False}]
    finished = runs.get(run)
    assert finished.state == states.SUCCEEDED
    assert finished.attempt == "attempt"
    assert (finished.worker or "").endswith(f":{os.getpid()}")


def test_run_records_error(runs: MetadataRuns) -> None:
    run = runs.create()
    assert runs.run(run, Compute(error=ValueError("bad index"))) == RunOutcome.FAILED
    failed = runs.get(run)
    assert failed.state == states.FAILED
    assert failed.error == "Setting metadata for this job's outputs failed: bad index"
    assert "ValueError: bad index" in (failed.admin_detail or "")


def test_second_delivery_of_finished_run_computes_nothing(runs: MetadataRuns) -> None:
    run = runs.create()
    compute = Compute()
    assert runs.run(run, compute) == RunOutcome.SUCCEEDED
    assert runs.run(run, compute, attempt="second") == RunOutcome.DUPLICATE
    assert len(compute.calls) == 1
    finished = runs.get(run)
    assert finished.state == states.SUCCEEDED
    assert finished.duplicate_deliveries == 1
    assert finished.attempt == "attempt"


def test_interrupted_run_fails_by_default(runs: MetadataRuns) -> None:
    # A run left running with the job's lock free: the process computing it died.
    run = runs.create(state=states.RUNNING, attempt="dead", worker="worker1:123")
    compute = Compute()
    assert runs.run(run, compute) == RunOutcome.FAILED
    assert compute.calls == []
    failed = runs.get(run)
    assert failed.state == states.FAILED
    assert failed.interruptions == 1
    assert failed.error == INTERRUPTED_MESSAGE.format(worker="worker1:123")


def test_interrupted_run_starts_again_within_max_interruptions(runs: MetadataRuns) -> None:
    run = runs.create(state=states.RUNNING, attempt="dead", worker="worker1:123")
    compute = Compute()
    assert runs.run(run, compute, max_interruptions=1) == RunOutcome.SUCCEEDED
    assert len(compute.calls) == 1
    finished = runs.get(run)
    assert finished.state == states.SUCCEEDED
    assert finished.interruptions == 1


def test_run_for_ended_job_computes_nothing(runs: MetadataRuns) -> None:
    run = runs.create(job_state=Job.states.DELETED)
    compute = Compute()
    assert runs.run(run, compute) == RunOutcome.FAILED
    assert compute.calls == []
    assert runs.get(run).error == JOB_ENDED_MESSAGE


def test_delivery_waits_for_the_process_holding_the_job_lock(runs: MetadataRuns) -> None:
    run = runs.create()
    compute = Compute()
    outcomes: list[RunOutcome] = []
    with runs.model.engine.connect() as connection, job_lock(connection, run.job_id, runs.job_directory):
        second = threading.Thread(target=lambda: outcomes.append(runs.run(run, compute, attempt="second")))
        second.start()
        second.join(1)
        assert second.is_alive()
        assert runs.get(run).state == states.QUEUED
    second.join(30)
    assert outcomes == [RunOutcome.SUCCEEDED]


def test_dead_process_fails_its_own_run_only(runs: MetadataRuns) -> None:
    run = runs.create(state=states.RUNNING, attempt="holder")
    with runs.session() as session:
        # A delivery that only waited for the lock has no claim on the run.
        record_dead_process(session, run.id, "waiter", -signal.SIGKILL, None)
    assert runs.get(run).state == states.RUNNING
    with runs.session() as session:
        record_dead_process(session, run.id, "holder", -signal.SIGKILL, None)
    failed = runs.get(run)
    assert failed.state == states.FAILED
    assert failed.error == PROCESS_DIED_MESSAGE
    assert "SIGKILL" in (failed.admin_detail or "")
    assert "out of memory" in (failed.admin_detail or "")


def test_process_that_died_before_starting_the_run_fails_it(runs: MetadataRuns) -> None:
    run = runs.create()
    with runs.session() as session:
        record_dead_process(session, run.id, "attempt", -signal.SIGABRT, None)
    failed = runs.get(run)
    assert failed.state == states.FAILED
    assert failed.error == PROCESS_DIED_MESSAGE


def test_process_ended_by_time_limit(runs: MetadataRuns) -> None:
    run = runs.create(state=states.RUNNING, attempt="holder", time_limit=30)
    with runs.session() as session:
        record_dead_process(session, run.id, "holder", -signal.SIGALRM, 30)
    assert runs.get(run).error == TIME_LIMIT_MESSAGE.format(limit=30)


def test_requeued_run_is_not_an_interruption(runs: MetadataRuns) -> None:
    run = runs.create(state=states.RUNNING, attempt="holder")
    with runs.session() as session:
        requeue_run(session, run.id, "holder")
    compute = Compute()
    assert runs.run(run, compute, attempt="next") == RunOutcome.SUCCEEDED
    finished = runs.get(run)
    assert finished.interruptions == 0
    assert finished.attempt == "next"
