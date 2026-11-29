"""Set a job's metadata in a process of its own and record the outcome in the job directory.

The celery task that starts a run is acknowledged late, so the broker delivers it again when
its worker dies. ``run_job_metadata`` makes a second delivery safe: the process that computes
the metadata holds a lock on the job for as long as it lives, and the run file tells a later
delivery what became of an earlier one.

The run file is ``metadata/run.json`` in the job's working directory. It is only written by a
process that holds the job's lock, or by the job's handler before it sends the first task.
"""

import fcntl
import json
import logging
import os
import signal
import socket
import time
import traceback
from collections.abc import (
    Callable,
    Iterator,
)
from contextlib import contextmanager
from dataclasses import (
    asdict,
    dataclass,
)
from enum import StrEnum
from typing import (
    Any,
    cast,
)
from uuid import uuid4

from sqlalchemy import (
    create_engine,
    select,
    Table,
    text,
)
from sqlalchemy.engine import (
    Connection,
    Engine,
)
from sqlalchemy.pool import NullPool

from galaxy.metadata.set_metadata import set_metadata_portable
from galaxy.model import Job
from galaxy.util import unicodify

log = logging.getLogger(__name__)

#: First key of the PostgreSQL advisory lock on a job; the second key is the job id.
ADVISORY_LOCK_NAMESPACE = 0x4A4D52  # "JMR"

INTERRUPTED_MESSAGE = (
    "Galaxy stopped setting metadata for this job's outputs because the process doing it was interrupted"
    " (last on {worker}). The outputs are kept but may be missing metadata."
)
TIME_LIMIT_MESSAGE = "Setting metadata for this job's outputs was stopped after {limit} seconds of computation."
PROCESS_DIED_MESSAGE = (
    "Galaxy stopped setting metadata for this job's outputs because the process doing it was killed."
    " The outputs are kept but may be missing metadata."
)
ERROR_MESSAGE = "Setting metadata for this job's outputs failed: {summary}"
NOT_SENT_MESSAGE = "Galaxy could not start setting metadata for this job's outputs."
JOB_ENDED_MESSAGE = "The job ended before metadata was set for its outputs."


class InvalidRunFile(Exception):
    """The run file can't be read as a metadata run."""


job_table = cast(Table, Job.__table__)


class RunState(StrEnum):
    QUEUED = "queued"
    RUNNING = "running"
    SUCCEEDED = "succeeded"
    FAILED = "failed"


class RunOutcome(StrEnum):
    #: The run ended in this delivery.
    SUCCEEDED = "succeeded"
    FAILED = "failed"
    #: The run had ended before this delivery.
    DUPLICATE = "duplicate"
    #: The delivery is for a run the job no longer has.
    GONE = "gone"
    #: Another delivery took over the run while this one computed, and has not finished it.
    SUPERSEDED = "superseded"


@dataclass
class MetadataRun:
    """Where setting a job's metadata in celery stands."""

    #: Names this run in its tasks and in the message that tells the handler it ended.
    id: str
    state: RunState = RunState.QUEUED
    #: How often a process setting the metadata died without recording a result.
    interruptions: int = 0
    #: Identifies the process that set the run to running, so only its owner changes it.
    attempt: str | None = None
    #: ``hostname:pid`` of the process that last set the run to running.
    worker: str | None = None
    #: Why the run failed, shown to the user.
    error: str | None = None
    #: Details of the failure for admins.
    admin_detail: str | None = None

    @property
    def finished(self) -> bool:
        return self.state in (RunState.SUCCEEDED, RunState.FAILED)

    def fail(self, error: str, admin_detail: str | None = None) -> None:
        self.state = RunState.FAILED
        self.error = error
        self.admin_detail = admin_detail


def _run_path(tool_job_working_directory: str) -> str:
    return os.path.join(tool_job_working_directory, "metadata", "run.json")


def read_run(tool_job_working_directory: str) -> MetadataRun | None:
    """The job's metadata run, None if it has none."""
    path = _run_path(tool_job_working_directory)
    try:
        # The job can write to its working directory, so don't follow a link it left here.
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW)
    except FileNotFoundError:
        return None
    except OSError as e:
        raise InvalidRunFile(f"Cannot open metadata run file {path}: {e}") from e
    try:
        with os.fdopen(fd) as f:
            values = json.load(f)
        values["state"] = RunState(values["state"])
        return MetadataRun(**values)
    except (ValueError, TypeError, KeyError) as e:
        raise InvalidRunFile(f"Metadata run file {path} is not a metadata run: {e}") from e


def _write_temporary(tool_job_working_directory: str, run: MetadataRun) -> str:
    temporary_path = f"{_run_path(tool_job_working_directory)}.{uuid4().hex}"
    fd = os.open(temporary_path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o666)
    try:
        with os.fdopen(fd, "w") as f:
            json.dump(asdict(run), f)
            f.flush()
            os.fsync(f.fileno())
    except BaseException:
        os.unlink(temporary_path)
        raise
    return temporary_path


def write_run(tool_job_working_directory: str, run: MetadataRun) -> None:
    temporary_path = _write_temporary(tool_job_working_directory, run)
    try:
        # Readers see the old file or the new one, never part of one.
        os.replace(temporary_path, _run_path(tool_job_working_directory))
    except BaseException:
        os.unlink(temporary_path)
        raise


def create_run(tool_job_working_directory: str) -> MetadataRun:
    """Record that the job has a metadata run to compute, and return it.

    Called by the job's handler before it sends the task. Returns the job's run if it already
    has one, so two passes at finishing a job wait for the same run.
    """
    run = MetadataRun(id=uuid4().hex)
    temporary_path = _write_temporary(tool_job_working_directory, run)
    try:
        # Unlike a rename, a link fails if the run file exists.
        os.link(temporary_path, _run_path(tool_job_working_directory))
    except FileExistsError:
        existing = read_run(tool_job_working_directory)
        assert existing is not None
        return existing
    finally:
        os.unlink(temporary_path)
    return run


def remove_run(tool_job_working_directory: str) -> None:
    try:
        os.unlink(_run_path(tool_job_working_directory))
    except FileNotFoundError:
        pass


@contextmanager
def job_lock(connection: Connection, job_id: int, tool_job_working_directory: str, wait: bool = True) -> Iterator[bool]:
    """Hold the lock on setting ``job_id``'s metadata. Yields whether the lock is held.

    With ``wait`` this waits for a process that already holds the lock; without it, it yields
    False if there is one. The lock ends with the process that took it: PostgreSQL releases an
    advisory lock when its session ends, and the kernel releases a ``flock`` when the file is
    closed.
    """
    if connection.dialect.name == "postgresql":
        keys = {"namespace": ADVISORY_LOCK_NAMESPACE, "job_id": job_id % 2**31}
        if not wait:
            # A transaction lock, so a pooled connection can't go back to its pool holding it.
            try:
                yield bool(
                    connection.execute(text("SELECT pg_try_advisory_xact_lock(:namespace, :job_id)"), keys).scalar()
                )
            finally:
                connection.rollback()
            return
        # Have the server notice a holder whose host dropped off the network, and release its lock.
        connection.execute(text("SET tcp_keepalives_idle = 60"))
        connection.execute(text("SET tcp_keepalives_interval = 10"))
        connection.execute(text("SET tcp_keepalives_count = 6"))
        connection.execute(text("SELECT pg_advisory_lock(:namespace, :job_id)"), keys)
        connection.commit()
        try:
            yield True
        finally:
            connection.execute(text("SELECT pg_advisory_unlock(:namespace, :job_id)"), keys)
            connection.commit()
    else:
        # Other databases run Galaxy and celery on one host, where a file lock does the same.
        lock_path = os.path.join(tool_job_working_directory, "metadata", ".set_metadata.lock")
        fd = os.open(lock_path, os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o666)
        try:
            try:
                fcntl.flock(fd, fcntl.LOCK_EX if wait else fcntl.LOCK_EX | fcntl.LOCK_NB)
                acquired = True
            except BlockingIOError:
                acquired = False
            yield acquired
        finally:
            os.close(fd)


def _claim_run(
    connection: Connection,
    run_id: str,
    job_id: int,
    attempt: str,
    tool_job_working_directory: str,
    max_interruptions: int,
) -> RunOutcome | None:
    """Set the run to running for ``attempt``. Returns an outcome if there is nothing to compute."""
    run = read_run(tool_job_working_directory)
    if run is None or run.id != run_id:
        return RunOutcome.GONE
    if run.finished:
        return RunOutcome.DUPLICATE
    job_state = connection.execute(select(job_table.c.state).where(job_table.c.id == job_id)).scalar()
    connection.commit()
    if job_state is None or job_state in Job.finished_states:
        run.fail(JOB_ENDED_MESSAGE)
        write_run(tool_job_working_directory, run)
        return RunOutcome.FAILED
    if run.state == RunState.RUNNING:
        # The lock is free, so the process that set the run to running died without recording a result.
        run.interruptions += 1
        if run.interruptions > max_interruptions:
            run.fail(
                INTERRUPTED_MESSAGE.format(worker=run.worker),
                f"Interrupted {run.interruptions} time(s), metadata_max_interruptions is {max_interruptions}.",
            )
            write_run(tool_job_working_directory, run)
            return RunOutcome.FAILED
    run.state = RunState.RUNNING
    run.attempt = attempt
    run.worker = f"{socket.gethostname()}:{os.getpid()}"
    write_run(tool_job_working_directory, run)
    return None


def run_job_metadata(
    database_connection: str,
    run_id: str,
    job_id: int,
    attempt: str,
    tool_job_working_directory: str,
    extended_metadata_collection: bool,
    max_interruptions: int = 0,
    time_limit: int | None = None,
    compute: Callable[..., Any] = set_metadata_portable,
) -> RunOutcome:
    """Compute the metadata for run ``run_id`` unless an earlier delivery already did.

    Runs in the process that computes the metadata. That process holds the job's lock itself,
    because it can outlive the celery worker that started it.
    """
    # A finished run stays finished, and a job that is cleaned up has no run, so don't lock for those.
    run = read_run(tool_job_working_directory)
    if run is None or run.id != run_id:
        return RunOutcome.GONE
    if run.finished:
        return RunOutcome.DUPLICATE
    engine = create_engine(database_connection, poolclass=NullPool)
    try:
        with engine.connect() as connection, job_lock(connection, job_id, tool_job_working_directory):
            outcome = _claim_run(connection, run_id, job_id, attempt, tool_job_working_directory, max_interruptions)
            if outcome is not None:
                return outcome
            if time_limit:
                # Nothing handles the signal, so it ends this process even inside a C extension.
                # The celery worker records the failure, see ``record_dead_process``.
                signal.setitimer(signal.ITIMER_REAL, time_limit)
            error: BaseException | None = None
            admin_detail = None
            try:
                compute(
                    tool_job_working_directory=tool_job_working_directory,
                    extended_metadata_collection=extended_metadata_collection,
                )
            except (Exception, SystemExit) as e:
                error = e
                admin_detail = traceback.format_exc()
            finally:
                signal.setitimer(signal.ITIMER_REAL, 0)
            # Only while this attempt still owns the run: if the lock was lost with the database
            # connection, a later delivery may have recorded an outcome already.
            run = read_run(tool_job_working_directory)
            if run is None or run.id != run_id:
                return RunOutcome.GONE
            if run.state != RunState.RUNNING or run.attempt != attempt:
                return RunOutcome.DUPLICATE if run.finished else RunOutcome.SUPERSEDED
            if error is None:
                run.state = RunState.SUCCEEDED
            else:
                run.fail(ERROR_MESSAGE.format(summary=unicodify(error) or type(error).__name__), admin_detail)
            write_run(tool_job_working_directory, run)
            return RunOutcome(run.state)
    finally:
        engine.dispose()


def record_dead_process(
    engine: Engine,
    run_id: str,
    job_id: int,
    attempt: str,
    tool_job_working_directory: str,
    exitcode: int,
    time_limit: int | None,
) -> bool | None:
    """Fail the run after the process computing it for ``attempt`` died with ``exitcode``.

    Returns whether the run has ended, None if the job no longer has it.
    """
    if exitcode == -signal.SIGALRM:
        error = TIME_LIMIT_MESSAGE.format(limit=time_limit)
    else:
        error = PROCESS_DIED_MESSAGE
    detail = f"The process setting metadata exited with code {exitcode}"
    if exitcode < 0:
        if -exitcode in signal.valid_signals():
            detail = f"{detail} (signal {signal.Signals(-exitcode).name})"
        if exitcode == -signal.SIGKILL:
            detail = f"{detail}. It may have run out of memory."
    # The dead process's database session may take a moment to end and release the lock.
    return fail_run(engine, run_id, job_id, attempt, tool_job_working_directory, error, detail, lock_timeout=5)


def record_error(
    engine: Engine, run_id: str, job_id: int, attempt: str, tool_job_working_directory: str, error: BaseException
) -> bool | None:
    """Fail the run after ``attempt`` could not record a result itself.

    Returns whether the run has ended, None if the job no longer has it.
    """
    return fail_run(
        engine,
        run_id,
        job_id,
        attempt,
        tool_job_working_directory,
        ERROR_MESSAGE.format(summary=unicodify(error) or type(error).__name__),
        "".join(traceback.format_exception(error)),
    )


def fail_run(
    engine: Engine,
    run_id: str,
    job_id: int,
    attempt: str | None,
    tool_job_working_directory: str,
    error: str,
    admin_detail: str | None = None,
    lock_timeout: float = 0,
) -> bool | None:
    """Fail the run if ``attempt`` was running it, or if no attempt has started it.

    Without an ``attempt`` this fails the run whichever attempt started it.

    A run that a live process is computing is left alone: that process holds the lock and
    records the outcome itself. Returns whether the run has ended, None if the job no longer
    has it.
    """

    def fail(run: MetadataRun) -> None:
        if attempt is None or run.state == RunState.QUEUED or run.attempt == attempt:
            run.fail(error, admin_detail)

    return _change_unlocked_run(engine, run_id, job_id, tool_job_working_directory, fail, lock_timeout)


def requeue_run(engine: Engine, run_id: str, job_id: int, attempt: str, tool_job_working_directory: str) -> None:
    """Hand the run back for another delivery after its computation was stopped on purpose."""

    def requeue(run: MetadataRun) -> None:
        if run.state == RunState.RUNNING and run.attempt == attempt:
            run.state = RunState.QUEUED
            run.attempt = None

    # The stopped process may take a moment to end and release the lock.
    _change_unlocked_run(engine, run_id, job_id, tool_job_working_directory, requeue, lock_timeout=10)


def _change_unlocked_run(
    engine: Engine,
    run_id: str,
    job_id: int,
    tool_job_working_directory: str,
    change: Callable[[MetadataRun], None],
    lock_timeout: float = 0,
) -> bool | None:
    """Apply ``change`` to the unfinished run unless a process holds the job's lock.

    Tries for the lock for up to ``lock_timeout`` seconds. Returns whether the run has ended,
    None if the job no longer has it.
    """
    run = read_run(tool_job_working_directory)
    if run is None or run.id != run_id:
        return None
    if run.finished:
        return True
    deadline = time.monotonic() + lock_timeout
    with engine.connect() as connection:
        while True:
            with job_lock(connection, job_id, tool_job_working_directory, wait=False) as locked:
                if locked:
                    run = read_run(tool_job_working_directory)
                    if run is None or run.id != run_id:
                        return None
                    if not run.finished:
                        change(run)
                        write_run(tool_job_working_directory, run)
                    return run.finished
            if time.monotonic() >= deadline:
                return False
            time.sleep(0.1)
