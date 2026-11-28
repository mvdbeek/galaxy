"""Set job metadata in celery without holding a job runner's worker threads."""

import threading
import time
from collections.abc import Callable
from dataclasses import dataclass
from queue import (
    Empty,
    Queue,
)
from typing import (
    Any,
    TYPE_CHECKING,
    TypeVar,
)

from galaxy.util.custom_logging import get_logger

if TYPE_CHECKING:
    from celery.result import AsyncResult

    from galaxy.jobs.runners import JobState

log = get_logger(__name__)

#: The longest a pending task goes unchecked, in seconds.
MAX_CHECK_INTERVAL = 30.0

JobStateT = TypeVar("JobStateT", bound="JobState")


@dataclass
class _MetadataTask:
    job_state: "JobState"
    then: Callable[[Any], None]
    task_kwargs: dict[str, Any]
    result: "AsyncResult | None" = None
    check_interval: float = 0.0
    next_check: float = 0.0

    @property
    def job_id(self) -> Any:
        return self.task_kwargs["job_id"]


class CeleryMetadataTasks:
    """Send ``set_job_metadata`` tasks for a job runner and wait for their results on one thread.

    Once a task is done, successful or not, ``put_work`` puts ``(then, job_state)`` on the
    runner's work queue, so a worker thread finishes the job. There is no timeout: a job waits for its task
    however long celery takes.

    The thread that sends a task also polls its result, since celery's result backend is
    thread-local and the RPC backend delivers a result only to the thread that sent the task.
    The thread starts with the first task, so runners that never use a celery metadata
    strategy don't get one. A task is first checked after ``poll_interval`` seconds, and the
    interval doubles after each check up to ``MAX_CHECK_INTERVAL``, so many long tasks cost
    few result backend reads.
    """

    def __init__(
        self,
        runner_name: str,
        put_work: Callable[[tuple[Callable[[Any], None], "JobState"]], None],
        poll_interval: float,
    ) -> None:
        self._thread_name = f"{runner_name}.metadata_tasks"
        self._put_work = put_work
        self._poll_interval = poll_interval
        self._submitted: Queue[_MetadataTask | None] = Queue()
        # Only accessed from the thread.
        self._pending: list[_MetadataTask] = []
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self._thread_lock = threading.Lock()

    def submit(self, job_state: JobStateT, then: Callable[[JobStateT], None], task_kwargs: dict[str, Any]) -> None:
        """Send ``set_job_metadata(**task_kwargs)``, then queue ``then(job_state)`` once it is done."""
        self._submitted.put(_MetadataTask(job_state=job_state, then=then, task_kwargs=task_kwargs))
        with self._thread_lock:
            if self._thread is None:
                self._thread = threading.Thread(name=self._thread_name, target=self._run, daemon=True)
                self._thread.start()

    def shutdown(self) -> None:
        """Stop waiting. Jobs still waiting are left to the runner's recovery on the next start."""
        self._stop.set()
        self._submitted.put(None)
        with self._thread_lock:
            thread = self._thread
        if thread is not None:
            thread.join(self._poll_interval + 5)

    def _run(self) -> None:
        next_poll = time.monotonic()
        while not self._stop.is_set():
            try:
                wait = next_poll - time.monotonic()
                try:
                    task = self._submitted.get(timeout=wait) if wait > 0 else self._submitted.get_nowait()
                except Empty:
                    task = None
                if task is not None:
                    self._send(task)
                if time.monotonic() >= next_poll:
                    self._poll()
                    next_poll = time.monotonic() + self._poll_interval
            except Exception:
                # Jobs only finish while this thread runs, so it must outlive any error.
                log.exception("Unexpected error in %s", self._thread_name)
                next_poll = time.monotonic() + self._poll_interval
        if self._pending:
            log.info("%s stopped with %d metadata tasks still running", self._thread_name, len(self._pending))

    def _send(self, task: _MetadataTask) -> None:
        # galaxy.celery.tasks imports galaxy.jobs, which imports galaxy.jobs.runners and this module.
        from galaxy.celery.tasks import set_job_metadata

        try:
            log.debug("Dispatching external metadata execution to celery for job: %s", task.job_id)
            task.result = set_job_metadata.delay(**task.task_kwargs)
        except Exception:
            log.exception("(%s) Failed to send metadata task", task.job_id)
            self._continue(task)
            return
        task.check_interval = self._poll_interval
        task.next_check = time.monotonic() + task.check_interval
        self._pending.append(task)

    def _poll(self) -> None:
        still_pending = []
        now = time.monotonic()
        for index, task in enumerate(self._pending):
            assert task.result is not None
            if task.next_check > now:
                still_pending.append(task)
                continue
            try:
                ready = task.result.ready()
                failed = ready and task.result.failed()
            except Exception:
                # The result backend is likely unavailable, so stop this round and keep every task.
                log.exception("Failed to check metadata task results, retrying in %s seconds", self._poll_interval)
                still_pending.extend(self._pending[index:])
                break
            if not ready:
                task.check_interval = min(task.check_interval * 2, MAX_CHECK_INTERVAL)
                task.next_check = now + task.check_interval
                still_pending.append(task)
                continue
            if failed:
                log.error("(%s) Metadata task %s failed: %r", task.job_id, task.result.id, task.result.result)
            else:
                log.debug("(%s) Metadata task %s finished", task.job_id, task.result.id)
            self._continue(task)
        self._pending = still_pending

    def _continue(self, task: _MetadataTask) -> None:
        self._put_work((task.then, task.job_state))
