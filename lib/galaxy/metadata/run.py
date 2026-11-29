"""Set a job's metadata in a process of its own and record the outcome in ``job_metadata_run``.

The celery task that starts a run is acknowledged late, so the broker delivers it again when
its worker dies. ``run_job_metadata`` makes a second delivery safe: the process that computes
the metadata holds a lock on the job for as long as it lives, and the run's row tells a later
delivery what became of an earlier one.
"""

import fcntl
import logging
import os
import signal
import socket
import traceback
from collections.abc import (
    Callable,
    Iterator,
)
from contextlib import contextmanager
from enum import StrEnum
from typing import (
    Any,
    cast,
)

from sqlalchemy import (
    and_,
    create_engine,
    or_,
    select,
    Table,
    text,
    update,
)
from sqlalchemy.engine import Connection
from sqlalchemy.orm import (
    scoped_session,
    Session,
)
from sqlalchemy.pool import NullPool

from galaxy.metadata.set_metadata import set_metadata_portable
from galaxy.model import (
    Job,
    JobMetadataRun,
)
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

run_table = cast(Table, JobMetadataRun.__table__)
job_table = cast(Table, Job.__table__)
states = JobMetadataRun.states


class RunOutcome(StrEnum):
    #: The run ended in this delivery.
    SUCCEEDED = "succeeded"
    FAILED = "failed"
    #: The run had ended before this delivery.
    DUPLICATE = "duplicate"


@contextmanager
def job_lock(connection: Connection, job_id: int, tool_job_working_directory: str) -> Iterator[None]:
    """Hold the lock on setting ``job_id``'s metadata, waiting for a process that already holds it.

    The lock ends with the process that took it: PostgreSQL releases an advisory lock when its
    session ends, and the kernel releases a ``flock`` when the file is closed.
    """
    if connection.dialect.name == "postgresql":
        # Have the server notice a holder whose host dropped off the network, and release its lock.
        connection.execute(text("SET tcp_keepalives_idle = 60"))
        connection.execute(text("SET tcp_keepalives_interval = 10"))
        connection.execute(text("SET tcp_keepalives_count = 6"))
        connection.execute(
            text("SELECT pg_advisory_lock(:namespace, :job_id)"),
            {"namespace": ADVISORY_LOCK_NAMESPACE, "job_id": job_id % 2**31},
        )
        connection.commit()
        try:
            yield
        finally:
            connection.execute(
                text("SELECT pg_advisory_unlock(:namespace, :job_id)"),
                {"namespace": ADVISORY_LOCK_NAMESPACE, "job_id": job_id % 2**31},
            )
            connection.commit()
    else:
        # Other databases run Galaxy and celery on one host, where a file lock does the same.
        lock_path = os.path.join(tool_job_working_directory, "metadata", ".set_metadata.lock")
        fd = os.open(lock_path, os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX)
            yield
        finally:
            os.close(fd)


def _count_duplicate(connection: Connection, run_id: int) -> RunOutcome:
    connection.execute(
        update(run_table)
        .where(run_table.c.id == run_id)
        .values(duplicate_deliveries=run_table.c.duplicate_deliveries + 1)
    )
    connection.commit()
    return RunOutcome.DUPLICATE


def _claim_run(connection: Connection, run_id: int, attempt: str, max_interruptions: int) -> RunOutcome | None:
    """Set the run to running for ``attempt``. Returns an outcome if there is nothing to compute."""
    row = connection.execute(
        select(run_table.c.state, run_table.c.interruptions, run_table.c.worker, job_table.c.state.label("job_state"))
        .select_from(run_table.join(job_table, job_table.c.id == run_table.c.job_id))
        .where(run_table.c.id == run_id)
    ).one()
    if row.state in JobMetadataRun.finished_states:
        return _count_duplicate(connection, run_id)
    if row.job_state in Job.finished_states:
        connection.execute(
            update(run_table).where(run_table.c.id == run_id).values(state=states.FAILED, error=JOB_ENDED_MESSAGE)
        )
        connection.commit()
        return RunOutcome.FAILED
    interruptions = row.interruptions
    if row.state == states.RUNNING:
        # The lock is free, so the process that set the run to running died without recording a result.
        interruptions += 1
        if interruptions > max_interruptions:
            connection.execute(
                update(run_table)
                .where(run_table.c.id == run_id)
                .values(
                    state=states.FAILED,
                    interruptions=interruptions,
                    error=INTERRUPTED_MESSAGE.format(worker=row.worker),
                    admin_detail=f"Interrupted {interruptions} time(s), metadata_max_interruptions is {max_interruptions}.",
                )
            )
            connection.commit()
            return RunOutcome.FAILED
    connection.execute(
        update(run_table)
        .where(run_table.c.id == run_id)
        .values(
            state=states.RUNNING,
            interruptions=interruptions,
            attempt=attempt,
            worker=f"{socket.gethostname()}:{os.getpid()}",
        )
    )
    connection.commit()
    return None


def run_job_metadata(
    database_connection: str,
    run_id: int,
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
    engine = create_engine(database_connection, poolclass=NullPool)
    try:
        with engine.connect() as connection:
            # A finished run stays finished, and its job's files may be gone, so don't lock for it.
            state = connection.execute(select(run_table.c.state).where(run_table.c.id == run_id)).scalar_one()
            if state in JobMetadataRun.finished_states:
                return _count_duplicate(connection, run_id)
            connection.commit()
            with job_lock(connection, job_id, tool_job_working_directory):
                return _run_locked(
                    connection,
                    run_id,
                    attempt,
                    tool_job_working_directory,
                    extended_metadata_collection,
                    max_interruptions,
                    time_limit,
                    compute,
                )
    finally:
        engine.dispose()


def _run_locked(
    connection: Connection,
    run_id: int,
    attempt: str,
    tool_job_working_directory: str,
    extended_metadata_collection: bool,
    max_interruptions: int,
    time_limit: int | None,
    compute: Callable[..., Any],
) -> RunOutcome:
    if (outcome := _claim_run(connection, run_id, attempt, max_interruptions)) is not None:
        return outcome
    if time_limit:
        # Nothing handles the signal, so it ends this process even inside a C extension.
        # The celery worker records the failure, see ``record_dead_process``.
        signal.setitimer(signal.ITIMER_REAL, time_limit)
    try:
        compute(
            tool_job_working_directory=tool_job_working_directory,
            extended_metadata_collection=extended_metadata_collection,
        )
    except (Exception, SystemExit) as e:
        signal.setitimer(signal.ITIMER_REAL, 0)
        values = dict(
            state=states.FAILED,
            error=ERROR_MESSAGE.format(summary=unicodify(e) or type(e).__name__),
            admin_detail=traceback.format_exc(),
        )
    else:
        signal.setitimer(signal.ITIMER_REAL, 0)
        values = dict(state=states.SUCCEEDED)
    # Only while this attempt still owns the run: if the lock was lost with the database
    # connection, a later delivery may have recorded an outcome already.
    result = connection.execute(
        update(run_table)
        .where(run_table.c.id == run_id, run_table.c.state == states.RUNNING, run_table.c.attempt == attempt)
        .values(**values)
    )
    connection.commit()
    return RunOutcome(values["state"]) if result.rowcount else RunOutcome.DUPLICATE


def latest_metadata_run(session: Session | scoped_session[Session], job_id: int) -> JobMetadataRun | None:
    return session.scalars(
        select(JobMetadataRun).where(JobMetadataRun.job_id == job_id).order_by(JobMetadataRun.id.desc()).limit(1)
    ).first()


def record_dead_process(
    connection: Connection | Session | scoped_session[Session],
    run_id: int,
    attempt: str,
    exitcode: int,
    time_limit: int | None,
) -> None:
    """Fail the run after the process computing it for ``attempt`` died with ``exitcode``."""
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
    _fail_run(connection, run_id, attempt, error=error, admin_detail=detail)


def record_error(
    connection: Connection | Session | scoped_session[Session], run_id: int, attempt: str, error: BaseException
) -> None:
    """Fail the run after the process computing it for ``attempt`` could not record a result itself."""
    _fail_run(
        connection,
        run_id,
        attempt,
        error=ERROR_MESSAGE.format(summary=unicodify(error) or type(error).__name__),
        admin_detail="".join(traceback.format_exception(error)),
    )


def requeue_run(connection: Connection | Session | scoped_session[Session], run_id: int, attempt: str) -> None:
    """Hand the run back for another delivery after its computation was stopped on purpose."""
    connection.execute(
        update(run_table)
        .where(run_table.c.id == run_id, run_table.c.state == states.RUNNING, run_table.c.attempt == attempt)
        .values(state=states.QUEUED, attempt=None)
    )
    connection.commit()


def _fail_run(
    connection: Connection | Session | scoped_session[Session], run_id: int, attempt: str, error: str, admin_detail: str
) -> None:
    """Fail the run if ``attempt`` was running it, or if its process ended before any attempt started it.

    A run that another attempt is running is left alone: this delivery only waited for the lock.
    """
    connection.execute(
        update(run_table)
        .where(
            run_table.c.id == run_id,
            or_(
                and_(run_table.c.state == states.RUNNING, run_table.c.attempt == attempt),
                run_table.c.state == states.QUEUED,
            ),
        )
        .values(state=states.FAILED, error=error, admin_detail=admin_detail)
    )
    connection.commit()
