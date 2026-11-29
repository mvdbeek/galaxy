import os
import signal
import threading
from collections.abc import Callable
from typing import Any

import pytest
from sqlalchemy.engine import Engine

from galaxy.metadata.run import (
    create_run,
    fail_run,
    INTERRUPTED_MESSAGE,
    InvalidRunFile,
    JOB_ENDED_MESSAGE,
    job_lock,
    MetadataRun,
    NOT_SENT_MESSAGE,
    PROCESS_DIED_MESSAGE,
    read_run,
    record_dead_process,
    remove_run,
    requeue_run,
    run_job_metadata,
    RunOutcome,
    RunState,
    TIME_LIMIT_MESSAGE,
    write_run,
)
from galaxy.model import (
    Job,
    mapping,
)


class Compute:
    def __init__(self, error: Exception | None = None) -> None:
        self.error = error
        self.calls: list[dict[str, Any]] = []

    def __call__(self, **kwargs: Any) -> None:
        self.calls.append(kwargs)
        if self.error:
            raise self.error


class MetadataRuns:
    """A job with a working directory and a metadata run in it."""

    def __init__(self, database_connection: str, job_directory: str) -> None:
        self.database_connection = database_connection
        self.job_directory = job_directory
        self.model = mapping.init(job_directory, database_connection, create_tables=True)
        self.job_id = self._create_job(Job.states.RUNNING)

    @property
    def engine(self) -> Engine:
        return self.model.engine

    def _create_job(self, state: str) -> int:
        with self.model.new_session() as session:
            job = Job()
            job.state = state
            session.add(job)
            session.commit()
            return job.id

    def set_job_state(self, state: str) -> None:
        with self.model.new_session() as session:
            job = session.get(Job, self.job_id)
            assert job
            job.state = state
            session.commit()

    def create(self, **values: Any) -> MetadataRun:
        run = create_run(self.job_directory)
        for name, value in values.items():
            setattr(run, name, value)
        write_run(self.job_directory, run)
        return run

    def get(self) -> MetadataRun:
        run = read_run(self.job_directory)
        assert run
        return run

    def run(self, run: MetadataRun, compute: Callable[..., Any], attempt: str = "attempt", **kwargs: Any) -> RunOutcome:
        return run_job_metadata(
            database_connection=self.database_connection,
            run_id=run.id,
            job_id=self.job_id,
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


def test_job_without_run(runs: MetadataRuns) -> None:
    assert read_run(runs.job_directory) is None


def test_run_succeeds(runs: MetadataRuns) -> None:
    run = runs.create()
    compute = Compute()
    assert runs.run(run, compute) == RunOutcome.SUCCEEDED
    assert compute.calls == [{"tool_job_working_directory": runs.job_directory, "extended_metadata_collection": False}]
    finished = runs.get()
    assert finished.state == RunState.SUCCEEDED
    assert finished.attempt == "attempt"
    assert (finished.worker or "").endswith(f":{os.getpid()}")


def test_run_records_error(runs: MetadataRuns) -> None:
    run = runs.create()
    assert runs.run(run, Compute(error=ValueError("bad index"))) == RunOutcome.FAILED
    failed = runs.get()
    assert failed.state == RunState.FAILED
    assert failed.error == "Setting metadata for this job's outputs failed: bad index"
    assert "ValueError: bad index" in (failed.admin_detail or "")


def test_second_delivery_of_finished_run_computes_nothing(runs: MetadataRuns) -> None:
    run = runs.create()
    compute = Compute()
    assert runs.run(run, compute) == RunOutcome.SUCCEEDED
    assert runs.run(run, compute, attempt="second") == RunOutcome.DUPLICATE
    assert len(compute.calls) == 1
    assert runs.get().attempt == "attempt"


def test_delivery_for_a_run_the_job_no_longer_has_computes_nothing(runs: MetadataRuns) -> None:
    earlier_run = runs.create()
    remove_run(runs.job_directory)
    compute = Compute()
    assert runs.run(earlier_run, compute) == RunOutcome.GONE
    current_run = runs.create()
    assert runs.run(earlier_run, compute) == RunOutcome.GONE
    assert compute.calls == []
    assert runs.get() == current_run


def test_interrupted_run_fails_by_default(runs: MetadataRuns) -> None:
    # A run left running with the job's lock free: the process computing it died.
    run = runs.create(state=RunState.RUNNING, attempt="dead", worker="worker1:123")
    compute = Compute()
    assert runs.run(run, compute) == RunOutcome.FAILED
    assert compute.calls == []
    failed = runs.get()
    assert failed.state == RunState.FAILED
    assert failed.interruptions == 1
    assert failed.error == INTERRUPTED_MESSAGE.format(worker="worker1:123")


def test_interrupted_run_starts_again_within_max_interruptions(runs: MetadataRuns) -> None:
    run = runs.create(state=RunState.RUNNING, attempt="dead", worker="worker1:123")
    compute = Compute()
    assert runs.run(run, compute, max_interruptions=1) == RunOutcome.SUCCEEDED
    assert len(compute.calls) == 1
    finished = runs.get()
    assert finished.state == RunState.SUCCEEDED
    assert finished.interruptions == 1


def test_run_for_ended_job_computes_nothing(runs: MetadataRuns) -> None:
    run = runs.create()
    runs.set_job_state(Job.states.DELETED)
    compute = Compute()
    assert runs.run(run, compute) == RunOutcome.FAILED
    assert compute.calls == []
    assert runs.get().error == JOB_ENDED_MESSAGE


def test_delivery_waits_for_the_process_holding_the_job_lock(runs: MetadataRuns) -> None:
    run = runs.create()
    compute = Compute()
    outcomes: list[RunOutcome] = []
    with runs.engine.connect() as connection, job_lock(connection, runs.job_id, runs.job_directory):
        second = threading.Thread(target=lambda: outcomes.append(runs.run(run, compute, attempt="second")))
        second.start()
        second.join(1)
        assert second.is_alive()
        assert runs.get().state == RunState.QUEUED
    second.join(30)
    assert outcomes == [RunOutcome.SUCCEEDED]


def test_dead_process_fails_its_own_run_only(runs: MetadataRuns) -> None:
    run = runs.create(state=RunState.RUNNING, attempt="holder")
    # A delivery that only waited for the lock has no claim on the run.
    assert not record_dead_process(
        runs.engine, run.id, runs.job_id, "waiter", runs.job_directory, -signal.SIGKILL, None
    )
    assert runs.get().state == RunState.RUNNING
    assert record_dead_process(runs.engine, run.id, runs.job_id, "holder", runs.job_directory, -signal.SIGKILL, None)
    failed = runs.get()
    assert failed.state == RunState.FAILED
    assert failed.error == PROCESS_DIED_MESSAGE
    assert "SIGKILL" in (failed.admin_detail or "")
    assert "out of memory" in (failed.admin_detail or "")


def test_run_of_a_live_process_is_left_to_that_process(runs: MetadataRuns) -> None:
    run = runs.create(state=RunState.RUNNING, attempt="holder")
    with runs.engine.connect() as connection, job_lock(connection, runs.job_id, runs.job_directory):
        assert not fail_run(runs.engine, run.id, runs.job_id, None, runs.job_directory, NOT_SENT_MESSAGE)
    assert runs.get().state == RunState.RUNNING


def test_process_that_died_before_starting_the_run_fails_it(runs: MetadataRuns) -> None:
    run = runs.create()
    assert record_dead_process(runs.engine, run.id, runs.job_id, "attempt", runs.job_directory, -signal.SIGABRT, None)
    failed = runs.get()
    assert failed.state == RunState.FAILED
    assert failed.error == PROCESS_DIED_MESSAGE


def test_process_ended_by_time_limit(runs: MetadataRuns) -> None:
    run = runs.create(state=RunState.RUNNING, attempt="holder")
    assert record_dead_process(runs.engine, run.id, runs.job_id, "holder", runs.job_directory, -signal.SIGALRM, 30)
    assert runs.get().error == TIME_LIMIT_MESSAGE.format(limit=30)


def test_requeued_run_is_not_an_interruption(runs: MetadataRuns) -> None:
    run = runs.create(state=RunState.RUNNING, attempt="holder")
    requeue_run(runs.engine, run.id, runs.job_id, "holder", runs.job_directory)
    compute = Compute()
    assert runs.run(run, compute, attempt="next") == RunOutcome.SUCCEEDED
    finished = runs.get()
    assert finished.interruptions == 0
    assert finished.attempt == "next"


def test_run_file_that_is_a_link_is_not_followed(runs: MetadataRuns, tmp_path) -> None:
    run = runs.create()
    elsewhere = tmp_path / "elsewhere.json"
    os.rename(tmp_path / "metadata" / "run.json", elsewhere)
    os.symlink(elsewhere, tmp_path / "metadata" / "run.json")
    with pytest.raises(InvalidRunFile):
        read_run(runs.job_directory)
    write_run(runs.job_directory, run)
    assert not os.path.islink(tmp_path / "metadata" / "run.json")


def test_run_file_that_is_not_a_run_is_invalid(runs: MetadataRuns, tmp_path) -> None:
    (tmp_path / "metadata" / "run.json").write_text('{"state": "done"}')
    with pytest.raises(InvalidRunFile):
        read_run(runs.job_directory)


def test_creating_a_run_twice_keeps_the_first(runs: MetadataRuns, tmp_path) -> None:
    run = create_run(runs.job_directory)
    assert create_run(runs.job_directory) == run
    assert runs.get() == run
    assert [path.name for path in (tmp_path / "metadata").iterdir()] == ["run.json"]


def test_attempt_that_lost_the_run_records_nothing(runs: MetadataRuns) -> None:
    run = runs.create()

    def lose_run(**kwargs: Any) -> None:
        # What a later delivery does after this attempt's lock was lost with its database session.
        taken = runs.get()
        taken.attempt = "later"
        write_run(runs.job_directory, taken)

    assert runs.run(run, lose_run) == RunOutcome.SUPERSEDED
    current = runs.get()
    assert current.state == RunState.RUNNING
    assert current.attempt == "later"


def test_run_the_job_no_longer_has_cannot_be_failed(runs: MetadataRuns) -> None:
    run = runs.create()
    remove_run(runs.job_directory)
    assert fail_run(runs.engine, run.id, runs.job_id, None, runs.job_directory, NOT_SENT_MESSAGE) is None
