"""Exercise handler polls against real databases, including PostgreSQL's ready window."""

import math
import os
from collections import Counter
from datetime import timedelta
from types import SimpleNamespace
from typing import (
    cast,
    TYPE_CHECKING,
)
from unittest.mock import Mock
from uuid import uuid4

import pytest
from sqlalchemy import (
    select,
    update,
)
from sqlalchemy.engine import make_url

from galaxy import model
from galaxy.exceptions import ToolExecutionError
from galaxy.jobs import (
    JobConfiguration,
    JobConfigurationLimits,
)
from galaxy.jobs.handler import (
    JOB_ERROR,
    JOB_USER_OVER_TOTAL_WALLTIME,
    JOB_WAIT,
    JobGrabber,
    JobHandlerQueue,
    JobHandlerStopQueue,
)
from galaxy.jobs.job_destination import JobDestination
from galaxy.jobs.manager import JobManager
from galaxy.jobs.mapper import (
    JobMappingException,
    JobNotReadyException,
    JobRunnerMapper,
    STOCK_RULES,
)
from galaxy.model.database_utils import DbUrl
from galaxy.model.unittest_utils import GalaxyDataTestApp
from galaxy.model.unittest_utils.model_testing_utils import create_and_drop_database
from galaxy.util import now
from galaxy.web_stack import ApplicationStack
from galaxy.web_stack.handlers import (
    ConfiguresHandlers,
    HANDLER_ASSIGNMENT_METHODS,
)

if TYPE_CHECKING:
    from galaxy.jobs import JobWrapper

WINDOW = 2


class HandlerJobWrapper:
    """Keep destination mapping real; replace runner preparation and output handling."""

    def __init__(self, job, harness, **kwds):
        self.job_id = job.id
        self.harness = harness
        self.app = harness.app
        self.tool = SimpleNamespace(
            id="handler_test",
            get_job_destination=lambda params: JobDestination(runner="dynamic", params={"type": "handler_test"}),
        )
        self.job_runner_mapper = JobRunnerMapper(cast("JobWrapper", self), Mock(), self.app.job_config)

    def get_job(self):
        return self.app.model.context.get(model.Job, self.job_id)

    @property
    def job_destination(self):
        return self.job_runner_mapper.get_job_destination({})

    def set_cached_job_destination(self, job_destination):
        return self.job_runner_mapper.cache_job_destination(job_destination)

    def fail(self, message):
        # Like JobWrapper.fail, resolve the destination first, mapping the job
        # if no destination is cached yet.
        attempts = len(self.harness.attempts)
        try:
            self.job_destination  # noqa: B018
        except JobMappingException:
            self.set_cached_job_destination(JobDestination(id="__fail__"))
        if len(self.harness.attempts) > attempts:
            self.harness.remapped_on_fail.append(self.job_id)
        job = self.get_job()
        job.info = str(message)
        job.set_state(model.Job.states.ERROR)

    def pause(self, job, message):
        job.set_state(model.Job.states.PAUSED)

    def is_ready_for_resubmission(self, job):
        return True


class HandlerHarness:
    def __init__(self, app, monkeypatch):
        self.app = app
        self.attempts = []
        self.dispatched = []
        self.deferred = {}
        self.unmappable: set[int] = set()
        self.remapped_on_fail: list[int] = []
        self.undispatchable: set[int] = set()
        self.selected: list[tuple[int | None, int | None]] = []
        self.destination = JobDestination(id="local", runner="local")
        app.job_config = SimpleNamespace(
            limits=JobConfigurationLimits(),
            handler_assignment_methods=[],
            handler_ready_window_size=WINDOW,
            dynamic_params=None,
            get_destination=lambda id: self.destination,
            handler_unassigned_job_recovery_min_age=None,
            handler_unassigned_job_recovery_max_age=JobConfiguration.DEFAULT_UNASSIGNED_JOB_RECOVERY_MAX_AGE,
        )
        app.config.track_jobs_in_database = True
        app.config.cache_user_job_count = True
        app.config.user_activation_on = False
        app.config.monitor_thread_join_timeout = 0
        app.execution_timer_factory = Mock()
        monkeypatch.setitem(STOCK_RULES, "handler_test", self.map_destination)
        self.queue = JobHandlerQueue(app, SimpleNamespace(put=self.dispatch, url_to_destination=Mock()))
        monkeypatch.setattr(self.queue, "job_wrapper", lambda job, **kwds: HandlerJobWrapper(job, self, **kwds))
        select_ready_jobs = self.queue._select_ready_jobs

        def record_candidates():
            jobs, cursors = select_ready_jobs()
            self.selected = [(job.user_id, job.session_id if job.user_id is None else None) for job in jobs]
            return jobs, cursors

        monkeypatch.setattr(self.queue, "_select_ready_jobs", record_candidates)

    def map_destination(self, job_id):
        self.attempts.append(job_id)
        if job_id in self.deferred:
            raise JobNotReadyException(job_state=self.deferred[job_id])
        if job_id in self.unmappable:
            raise JobMappingException("No destination can run this job.")
        return self.destination

    def dispatch(self, wrapper):
        if wrapper.job_id in self.undispatchable:
            raise RuntimeError("Runner unavailable.")
        self.dispatched.append(wrapper.job_id)
        job = wrapper.get_job()
        job.set_state(model.Job.states.QUEUED)
        job.destination_id = wrapper.job_destination.id

    def user(self):
        user = model.User(email=f"{uuid4()}@example.org")
        user.password = "unused"
        user.active = True
        self.app.model.context.add(user)
        self.app.model.context.commit()
        return user.id

    def session(self, user_id=None):
        session = model.GalaxySession(user_id=user_id)
        self.app.model.context.add(session)
        self.app.model.context.commit()
        return session.id

    def resubmitted_job(self, user_id):
        """A job awaiting resubmission through the dynamic test destination."""
        job_id = self.job(user_id, state="resubmitted")
        self.update_job(
            job_id, destination_id="dynamic", job_runner_name="dynamic", destination_params={"type": "handler_test"}
        )
        return job_id

    def update_job(self, job_id, **values):
        job = self.app.model.context.get(model.Job, job_id)
        for key, value in values.items():
            setattr(job, key, value)
        self.app.model.context.commit()

    def job(self, user_id=None, session_id=None, handler="main", state="new", input_state="ok"):
        session = self.app.model.context
        dataset = model.Dataset(state=input_state)
        hda = model.HistoryDatasetAssociation(dataset=dataset)
        job = model.Job()
        job.user_id = user_id
        job.session_id = session_id
        job.handler = handler
        job.state = state
        job.tool_id = "handler_test"
        job.add_input_dataset("input", hda)
        session.add_all([dataset, hda, job])
        session.commit()
        return job.id

    def recover_unassigned_jobs(self, min_age, max_age):
        """Enqueue jobs without a handler as Galaxy does, with ``db-preassign`` and this process as only handler."""
        handlers = ConfiguresHandlers(self.app)
        handlers._init_handler_assignment_methods({"assign": ["db-preassign"]})
        handlers._init_handlers({"processes": {self.app.config.server_name: {}}})
        job_config = self.app.job_config
        job_config.assign_handler = handlers.assign_handler
        job_config.assigns_handlers_in_database = handlers.assigns_handlers_in_database
        job_config.handler_unassigned_job_recovery_min_age = min_age
        job_config.handler_unassigned_job_recovery_max_age = max_age
        self.app.job_manager = JobManager(self.app)
        self.app.toolbox = SimpleNamespace(tool_for_job=lambda job, **kwds: None)
        self.app.config.is_fetch_with_celery_enabled = lambda: True
        self.queue.unassigned_job_recovery_interval = 0

    def unassigned_job(self, user_id, age, **values):
        job_id = self.job(user_id, handler=None)
        self.update_job(job_id, create_time=now() - timedelta(seconds=age), **values)
        return job_id

    def delete_input(self, job_id, purge=False):
        job = self.app.model.context.get(model.Job, job_id)
        hda = job.input_datasets[0].dataset
        hda.deleted = True
        if purge:
            hda.dataset.deleted = True
            hda.dataset.purged = True
        self.app.model.context.commit()

    def purge_input_dataset(self, job_id):
        job = self.app.model.context.get(model.Job, job_id)
        job.input_datasets[0].dataset.dataset.purged = True
        self.app.model.context.commit()

    def poll(self):
        self.attempts.clear()
        self.selected.clear()
        self.queue._JobHandlerQueue__monitor_step()  # type: ignore[attr-defined]
        if self.queue.track_jobs_in_database and self.app.model.engine.dialect.name == "postgresql":
            per_partition = Counter(self.selected)
            assert all(count <= WINDOW for count in per_partition.values()), f"ready window exceeded: {per_partition}"
            assert len(self.queue.job_wrappers) <= len(self.selected), "wrappers cached for unselected jobs"
        return self.attempts[:]


@pytest.fixture
def handler(request, tmp_path, monkeypatch):
    backend = getattr(request, "param", "postgresql")
    if backend == "postgresql":
        connection = os.environ.get("GALAXY_TEST_DBURI") or os.environ.get("GALAXY_TEST_CONNECT_POSTGRES_URI")
        if not connection or make_url(connection).get_backend_name() != "postgresql":
            pytest.skip("Set GALAXY_TEST_DBURI to a PostgreSQL URL to exercise the production ranked query")
        url = make_url(connection).set(database=f"galaxytest_handler_{uuid4().hex}")
        connection = url.render_as_string(hide_password=False)
    else:
        connection = f"sqlite:///{tmp_path / 'handler.sqlite'}"
    with create_and_drop_database(DbUrl(connection)):
        app = GalaxyDataTestApp(root=str(tmp_path), database_connection=connection)
        assert app.model.engine.dialect.name == backend
        try:
            yield HandlerHarness(app, monkeypatch)
        finally:
            app.model.context.remove()
            app.model.engine.dispose()


@pytest.mark.parametrize("backlog", [5, 21])
def test_mapper_deferral_does_not_starve_later_jobs(handler, backlog):
    user = handler.user()
    deferred = [handler.job(user) for _ in range(backlog)]
    handler.deferred.update(dict.fromkeys(deferred))
    ready = handler.job(user)
    other_user_job = handler.job(handler.user())

    for poll in range(math.ceil(backlog / WINDOW) + 1):
        attempts = handler.poll()
        assert len(set(attempts) - {other_user_job}) <= WINDOW
        if poll == 0:
            assert attempts[:WINDOW] == deferred[:WINDOW]
            assert other_user_job in handler.dispatched
    assert ready in handler.dispatched
    assert not set(deferred).intersection(handler.dispatched)

    handler.deferred.clear()
    for _ in range(backlog + 2):
        handler.poll()
    assert Counter(handler.dispatched) == Counter([*deferred, ready, other_user_job])


def test_new_arrivals_do_not_postpone_retry(handler):
    user = handler.user()
    original = [handler.job(user) for _ in range(6)]
    handler.deferred.update(dict.fromkeys(original))
    assert handler.poll() == original[:WINDOW]
    handler.deferred.clear()
    # Grow the tail faster than it can be drained. The original sweep must end
    # and retry the prefix anyway, without dispatching any job twice.
    for _ in range(3):
        for _ in range(3):
            job = handler.job(user)
            handler.deferred[job] = None
        assert len(handler.poll()) <= WINDOW
    assert Counter(handler.dispatched) == Counter(original)


@pytest.mark.parametrize("change", ["deleted", "error", "ok", "move", "remove", "inactive", "input"])
def test_sweep_cleans_up_unavailable_jobs(handler, change):
    user = handler.user()
    jobs = [handler.job(user) for _ in range(6)]
    handler.deferred.update(dict.fromkeys(jobs))
    handler.poll()
    assert len(handler.queue._ready_job_cursors) == 1
    session = handler.app.model.context
    for job_id in jobs:
        job = session.get(model.Job, job_id)
        if change == "move":
            job.handler = "other_handler"
        elif change == "remove":
            session.delete(job)
        elif change == "inactive":
            handler.app.config.user_activation_on = True
            job.user.active = False
        elif change == "input":
            job.input_datasets[0].dataset.dataset.state = model.Dataset.states.NEW
        else:
            job.state = change
    session.commit()
    assert handler.poll() == []
    assert handler.queue._ready_job_cursors == {}
    assert handler.queue._mapper_waiting_partitions == set()
    assert handler.queue.job_wrappers == {}
    assert handler.dispatched == []


def test_cancelling_sweep_tail_restarts_at_prefix(handler):
    user = handler.user()
    jobs = [handler.job(user) for _ in range(6)]
    handler.deferred.update(dict.fromkeys(jobs))
    handler.poll()
    handler.deferred.clear()
    for job in jobs[WINDOW:]:
        handler.update_job(job, state=model.Job.states.DELETED)
    assert handler.poll() == []
    assert handler.poll() == jobs[:WINDOW]
    assert handler.dispatched == jobs[:WINDOW]


def test_anonymous_sessions_have_independent_windows(handler):
    user = handler.user()
    anonymous = handler.session()
    assert anonymous == user  # Separate database sequences deliberately overlap.
    other_anonymous = handler.session()
    signed_in_sessions = [handler.session(user) for _ in range(2)]
    user_jobs = [handler.job(user, signed_in_sessions[i % 2]) for i in range(6)]
    anonymous_jobs = [handler.job(session_id=anonymous) for _ in range(6)]
    other_jobs = [handler.job(session_id=other_anonymous) for _ in range(6)]
    handler.deferred.update(dict.fromkeys([*user_jobs, *anonymous_jobs]))
    for i in range(3):
        attempts = handler.poll()
        window = slice(WINDOW * i, WINDOW * (i + 1))
        assert attempts == user_jobs[window] + anonymous_jobs[window] + other_jobs[window]
    assert handler.dispatched == other_jobs


@pytest.mark.parametrize("limit", ["destination", "user"])
def test_ordinary_limits_keep_front_window_and_cached_destinations(handler, limit):
    user = handler.user()
    jobs = [handler.job(user) for _ in range(4)]
    limits = handler.app.job_config.limits
    if limit == "destination":
        limits.destination_total_concurrent_jobs["local"] = 0
    else:
        handler.job(user, state="running")
        limits.registered_user_concurrent_jobs = 1
    assert handler.poll() == jobs[:WINDOW]
    assert handler.poll() == []  # Successful mappings are cached during ordinary waits.
    assert handler.queue._ready_job_cursors == {}
    assert handler.dispatched == []
    limits.destination_total_concurrent_jobs.clear()
    limits.registered_user_concurrent_jobs = None
    handler.poll()
    assert handler.dispatched == jobs[:WINDOW]
    handler.poll()
    assert handler.dispatched == jobs


def test_sweep_advances_through_ordinary_waits(handler):
    user = handler.user()
    jobs = [handler.job(user) for _ in range(6)]
    handler.deferred.update(dict.fromkeys(jobs[:WINDOW]))
    handler.app.job_config.limits.destination_total_concurrent_jobs["local"] = 0
    assert handler.poll() == jobs[:WINDOW]
    assert handler.poll() == jobs[WINDOW : 2 * WINDOW]
    handler.app.job_config.limits.destination_total_concurrent_jobs.clear()
    assert handler.poll() == jobs[2 * WINDOW :]
    assert handler.dispatched == jobs[2 * WINDOW :]


@pytest.mark.parametrize(
    "state,expected", [(None, JOB_WAIT), (JOB_WAIT, JOB_WAIT), (JOB_ERROR, JOB_ERROR), ("custom", "custom")]
)
def test_exception_state_is_preserved(handler, state, expected):
    job_id = handler.job(handler.user())
    handler.deferred[job_id] = state
    job = handler.app.model.context.get(model.Job, job_id)
    wrapper = handler.queue.job_wrapper(job)
    assert handler.queue._JobHandlerQueue__verify_job_ready(job, wrapper) == (expected, None)
    assert bool(handler.queue._mapper_waiting_partitions) == (expected == JOB_WAIT)


def test_nondefault_exception_state_uses_existing_poll_handling(handler):
    user = handler.user()
    jobs = [handler.job(user) for _ in range(3)]
    handler.deferred.update(dict.fromkeys(jobs[:WINDOW], JOB_USER_OVER_TOTAL_WALLTIME))
    handler.poll()
    session = handler.app.model.context
    assert [session.get(model.Job, job).state for job in jobs] == ["paused", "paused", "new"]
    assert handler.queue._ready_job_cursors == {}
    handler.poll()
    assert handler.dispatched == jobs[WINDOW:]


def test_input_validity_activation_and_handler_ownership(handler):
    user = handler.user()
    jobs = [handler.job(user) for _ in range(6)]
    handler.deferred.update(dict.fromkeys(jobs[:WINDOW]))
    foreign = handler.job(user, handler="other_handler")
    unready = handler.job(user, input_state="new")
    invalid = handler.job(user, input_state="error")
    inactive_user = handler.user()
    inactive = handler.job(inactive_user)
    handler.app.model.context.get(model.User, inactive_user).active = False
    handler.app.model.context.commit()
    handler.app.config.user_activation_on = True
    for _ in range(5):
        handler.poll()
    assert handler.dispatched == jobs[WINDOW:]
    session = handler.app.model.context
    assert session.get(model.Job, invalid).state == "paused"
    assert [session.get(model.Job, job).state for job in (foreign, unready, inactive)] == ["new"] * 3


@pytest.mark.parametrize("handler", ["sqlite", "postgresql"], indirect=True)
@pytest.mark.parametrize("input_state", sorted(model.Dataset.non_ready_states))
def test_input_deleted_while_not_ready(handler, input_state):
    waiting, deleted, purged, only_dataset_purged = (
        handler.job(handler.user(), input_state=input_state) for _ in range(4)
    )
    handler.delete_input(deleted)
    handler.delete_input(purged, purge=True)
    handler.purge_input_dataset(only_dataset_purged)
    handler.poll()
    session = handler.app.model.context
    states = [session.get(model.Job, job).state for job in (waiting, deleted, purged, only_dataset_purged)]
    assert states == ["new", "paused", "error", "error"]
    assert "was deleted before the job started" in session.get(model.Job, purged).info
    assert handler.dispatched == []


@pytest.mark.parametrize("handler", ["sqlite", "postgresql"], indirect=True)
def test_unassigned_jobs_inside_window_are_enqueued(handler):
    user = handler.user()
    too_recent = handler.unassigned_job(user, age=60)
    inside = handler.unassigned_job(user, age=3600)
    too_old = handler.unassigned_job(user, age=3 * 86400)
    imported = handler.unassigned_job(user, age=3600, imported=True)
    run_by_celery = handler.unassigned_job(user, age=3600, job_runner_external_id="celery-task-id")
    celery_fetch = handler.unassigned_job(user, age=3600, tool_id="__DATA_FETCH__")
    handler.poll()
    assert handler.dispatched == []
    handler.recover_unassigned_jobs(min_age=600, max_age=86400)
    handler.poll()
    assert handler.dispatched == [inside]
    session = handler.app.model.context
    for job in (too_recent, too_old, imported, run_by_celery, celery_fetch):
        assert session.get(model.Job, job).handler is None
        assert session.get(model.Job, job).state == "new"


def test_unassigned_job_locked_by_another_handler_is_skipped(handler):
    user = handler.user()
    locked = handler.unassigned_job(user, age=3600)
    free = handler.unassigned_job(user, age=3600)
    handler.recover_unassigned_jobs(min_age=600, max_age=86400)
    with handler.app.model.engine.connect() as other_handler:
        other_handler.execute(select(model.Job.id).where(model.Job.id == locked).with_for_update())
        handler.poll()
        assert handler.dispatched == [free]
        other_handler.rollback()
    handler.poll()
    assert handler.dispatched == [free, locked]


@pytest.mark.parametrize("handler", ["sqlite", "postgresql"], indirect=True)
def test_unassigned_jobs_that_fail_to_enqueue_leave_the_batch(handler, monkeypatch):
    user = handler.user()
    failing = [handler.unassigned_job(user, age=3600) for _ in range(2)]
    newer = handler.unassigned_job(user, age=3600)
    handler.recover_unassigned_jobs(min_age=600, max_age=86400)
    monkeypatch.setattr(handler.queue, "unassigned_job_recovery_batch_size", 2)
    job_manager = handler.app.job_manager
    enqueue = job_manager.enqueue
    attempts = []

    def fail_to_enqueue(job, **kwds):
        attempts.append(job.id)
        if job.id in failing:
            raise ToolExecutionError("Job handler assignment failed.", job=job)
        return enqueue(job, **kwds)

    monkeypatch.setattr(job_manager, "enqueue", fail_to_enqueue)
    for _ in range(3):
        handler.poll()
    assert handler.dispatched == [newer]
    assert attempts == [*failing, newer]
    session = handler.app.model.context
    assert [session.get(model.Job, job).handler for job in failing] == [None, None]


def test_resubmitted_jobs_bypass_ready_window(handler):
    user = handler.user()
    jobs = [handler.job(user) for _ in range(6)]
    handler.deferred.update(dict.fromkeys(jobs))
    handler.poll()
    resubmit = handler.job(user, state="resubmitted")
    handler.update_job(resubmit, destination_id="local", job_runner_name="local")
    handler.poll()
    assert handler.dispatched == [resubmit]


def test_restart_retries_prefix_and_handler_transfer_starts_fresh(handler, monkeypatch):
    user = handler.user()
    jobs = [handler.job(user) for _ in range(6)]
    handler.deferred.update(dict.fromkeys(jobs[: 2 * WINDOW]))
    handler.poll()
    restarted = HandlerHarness(handler.app, monkeypatch)
    restarted.deferred.update(handler.deferred)
    assert restarted.poll() == jobs[:WINDOW]
    for job in jobs:
        restarted.update_job(job, handler="other_handler")
    assert restarted.poll() == []
    assert restarted.queue._ready_job_cursors == {}
    other = HandlerHarness(handler.app, monkeypatch)
    other.app.config.server_name = "other_handler"
    other.deferred.update(handler.deferred)
    assert other.poll() == jobs[:WINDOW]
    assert other.poll() == jobs[WINDOW : 2 * WINDOW]
    assert other.poll() == jobs[2 * WINDOW :]
    assert other.dispatched == jobs[2 * WINDOW :]


@pytest.mark.parametrize("handler", ["sqlite"], indirect=True)
@pytest.mark.parametrize("database_queue", [True, False])
def test_unwindowed_queues_still_retry_deferred_jobs(handler, database_queue):
    handler.queue.track_jobs_in_database = database_queue
    user = handler.user()
    jobs = [handler.job(user) for _ in range(6)]
    handler.deferred.update(dict.fromkeys(jobs[:5]))
    if not database_queue:
        for job in jobs:
            handler.queue.put(job, "handler_test")
    assert handler.poll() == jobs
    assert handler.dispatched == jobs[5:]
    handler.deferred.clear()
    assert handler.poll() == jobs[:5]
    assert Counter(handler.dispatched) == Counter(jobs)
    assert handler.queue._ready_job_cursors == {}


@pytest.mark.parametrize("handler", ["sqlite", "postgresql"], indirect=True)
def test_deferred_resubmission_does_not_interrupt_other_jobs(handler):
    user = handler.user()
    resubmit = handler.resubmitted_job(user)
    handler.deferred[resubmit] = None
    ready = handler.job(user)
    handler.poll()
    assert handler.dispatched == [ready]
    assert handler.app.model.context.get(model.Job, resubmit).state == "resubmitted"
    handler.deferred.clear()
    handler.poll()
    assert handler.dispatched == [ready, resubmit]


@pytest.mark.parametrize("handler", ["sqlite", "postgresql"], indirect=True)
def test_unmappable_resubmission_fails_without_interrupting_other_jobs(handler):
    user = handler.user()
    resubmit = handler.resubmitted_job(user)
    handler.unmappable.add(resubmit)
    ready = handler.job(user)
    assert resubmit in handler.poll()
    # Failing the job must not map it again from the tool's default.
    assert handler.remapped_on_fail == []
    assert handler.dispatched == [ready]
    failed = handler.app.model.context.get(model.Job, resubmit)
    assert failed.state == "error"
    assert failed.info == "No destination can run this job."


@pytest.mark.parametrize("handler", ["sqlite", "postgresql"], indirect=True)
def test_resubmission_dispatch_error_does_not_interrupt_other_jobs(handler):
    user = handler.user()
    resubmit = handler.resubmitted_job(user)
    handler.undispatchable.add(resubmit)
    ready = handler.job(user)
    handler.poll()
    assert handler.dispatched == [ready]
    assert handler.app.model.context.get(model.Job, resubmit).state == "resubmitted"


@pytest.mark.parametrize("handler", ["sqlite", "postgresql"], indirect=True)
def test_unmappable_new_job_fails_without_mapping_again(handler):
    job = handler.job(handler.user())
    handler.unmappable.add(job)
    assert job in handler.poll()
    assert handler.remapped_on_fail == []
    failed = handler.app.model.context.get(model.Job, job)
    assert failed.state == "error"
    assert failed.info == "No destination can run this job."


@pytest.mark.parametrize("handler", ["sqlite", "postgresql"], indirect=True)
def test_job_deleted_while_over_walltime_keeps_outputs(handler):
    job_id = handler.job(handler.user())
    session = handler.app.model.context
    output = model.HistoryDatasetAssociation(dataset=model.Dataset(state="discarded"))
    session.get(model.Job, job_id).add_output_dataset("out1", output)
    session.commit()

    def delete_job(*args):
        with handler.app.model.engine.begin() as conn:
            conn.execute(update(model.Job).where(model.Job.id == job_id).values(state="deleting"))
        return JOB_USER_OVER_TOTAL_WALLTIME, handler.destination

    handler.queue._JobHandlerQueue__verify_job_ready = delete_job
    handler.poll()

    session.expire_all()
    assert session.get(model.Job, job_id).state == "deleting"
    assert session.get(model.Job, job_id).output_datasets[0].dataset.dataset.state == "discarded"


class StopQueueHarness:
    """Run the stop queue against a real database, recording the calls to the job runner."""

    def __init__(self, handler: HandlerHarness, monkeypatch):
        self.app = handler.app
        self.app.application_stack = ApplicationStack(self.app)
        self.handler = handler
        self.user_id = handler.user()
        self.stopped: list[int] = []
        # What another database connection sees while the job runner is called.
        self.committed_when_stopped: list[tuple[str, str]] = []
        self.unstoppable: set[int] = set()
        monkeypatch.setattr("galaxy.jobs.handler.JobWrapper", Mock())
        self.queue = JobHandlerStopQueue(self.app, SimpleNamespace(stop=self.stop))

    def stop(self, job, job_wrapper):
        self.stopped.append(job.id)
        self.committed_when_stopped.append(self.states(job.id))
        if job.id in self.unstoppable:
            raise RuntimeError("Runner unavailable.")

    def job(self, state="deleting", **values):
        job_id = self.handler.job(self.user_id, state=state)
        session = self.app.model.context
        output = model.HistoryDatasetAssociation(dataset=model.Dataset(state="running"))
        session.get(model.Job, job_id).add_output_dataset("out1", output)
        self.handler.update_job(job_id, **{"job_runner_name": "local", **values})
        return job_id

    def states(self, job_id):
        """The committed state of a job and of its output. On PostgreSQL this fails if one of the rows is locked."""
        stmt = select(model.Job.state, model.Dataset.state).join(model.Dataset, model.Dataset.job_id == model.Job.id)
        with self.app.model.engine.connect() as conn:
            job_state, dataset_state = conn.execute(
                stmt.where(model.Job.id == job_id).with_for_update(nowait=True)
            ).one()
        return job_state, dataset_state

    def poll(self):
        self.stopped.clear()
        self.committed_when_stopped.clear()
        self.queue._JobHandlerStopQueue__monitor_step()  # type: ignore[attr-defined]
        return self.stopped[:]


@pytest.fixture
def stop_queue(handler, monkeypatch):
    return StopQueueHarness(handler, monkeypatch)


BOTH_DATABASES = pytest.mark.parametrize("handler", ["sqlite", "postgresql"], indirect=True)


@BOTH_DATABASES
def test_stop_queue_commits_before_calling_the_runner(stop_queue):
    stop_queue.queue.delete_batch_size = 2
    jobs = [stop_queue.job() for _ in range(3)]
    never_dispatched = [stop_queue.job(job_runner_name=None) for _ in range(3)]
    foreign = stop_queue.job(handler="other_handler")

    assert stop_queue.poll() == jobs
    assert stop_queue.committed_when_stopped == [("deleted", "discarded")] * 3
    assert [stop_queue.states(job) for job in never_dispatched] == [("deleted", "discarded")] * 3
    assert stop_queue.states(foreign) == ("deleting", "running")
    assert stop_queue.poll() == []


@BOTH_DATABASES
def test_stop_queue_moves_stopping_jobs_to_stopped(stop_queue):
    job = stop_queue.job(state=model.Job.states.STOPPING)

    assert stop_queue.poll() == [job]
    assert stop_queue.committed_when_stopped == [("stopped", "running")]


@BOTH_DATABASES
def test_deleting_job_with_stderr_ends_in_error(stop_queue):
    job = stop_queue.job(tool_stderr="Something failed")

    assert stop_queue.poll() == [job]
    assert stop_queue.states(job) == ("error", "discarded")
    assert stop_queue.app.model.context.get(model.Job, job).info == "Something failed"


@BOTH_DATABASES
def test_runner_failure_is_retried_without_blocking_other_jobs(stop_queue, monkeypatch):
    clock = Mock(return_value=100.0)
    monkeypatch.setattr("galaxy.jobs.handler.time.monotonic", clock)
    jobs = [stop_queue.job() for _ in range(2)]
    stop_queue.unstoppable.add(jobs[0])

    assert stop_queue.poll() == jobs
    assert stop_queue.poll() == []
    clock.return_value += 1
    assert stop_queue.poll() == [jobs[0]]
    # The delay has doubled.
    clock.return_value += 1
    assert stop_queue.poll() == []
    stop_queue.unstoppable.clear()
    clock.return_value += 1
    assert stop_queue.poll() == [jobs[0]]
    clock.return_value += 1000
    assert stop_queue.poll() == []


@BOTH_DATABASES
def test_runner_failure_is_not_retried_forever(stop_queue, monkeypatch):
    clock = Mock(return_value=0.0)
    monkeypatch.setattr("galaxy.jobs.handler.time.monotonic", clock)
    stop_queue.queue.max_stop_attempts = 2
    job = stop_queue.job()
    stop_queue.unstoppable.add(job)

    attempts = []
    for _ in range(4):
        attempts.extend(stop_queue.poll())
        clock.return_value += 1000
    assert attempts == [job, job]


@BOTH_DATABASES
def test_job_that_fails_to_delete_does_not_block_its_batch(stop_queue, monkeypatch):
    jobs = [stop_queue.job(job_runner_name=None) for _ in range(3)]
    finish_deleting = model.Job.finish_deleting

    def fail_for_one_job(sa_session, job_ids, supports_skip_locked):
        if jobs[1] in job_ids:
            raise RuntimeError("Can't delete this job.")
        return finish_deleting(sa_session, job_ids, supports_skip_locked)

    monkeypatch.setattr(model.Job, "finish_deleting", staticmethod(fail_for_one_job))

    stop_queue.poll()
    assert [stop_queue.states(job)[0] for job in jobs] == ["deleted", "deleting", "deleted"]


@BOTH_DATABASES
def test_untracked_jobs_are_stopped_unless_finished(stop_queue):
    stop_queue.queue.track_jobs_in_database = False
    deleted, finished = stop_queue.job(state="deleted"), stop_queue.job(state="ok")
    # Cancelling a workflow invocation marks jobs as deleting without putting them in the queue.
    cancelled = stop_queue.job()
    for job in (deleted, finished):
        stop_queue.queue.put(job)

    assert stop_queue.poll() == [cancelled, deleted]
    assert stop_queue.states(cancelled) == ("deleted", "discarded")


@BOTH_DATABASES
def test_job_deleted_before_it_was_grabbed_is_finished(stop_queue):
    job = stop_queue.job(handler="_default_", job_runner_name=None)
    grabber = JobGrabber(
        stop_queue.app,
        handler_assignment_method=(
            HANDLER_ASSIGNMENT_METHODS.DB_SKIP_LOCKED
            if stop_queue.app.application_stack.supports_skip_locked()
            else HANDLER_ASSIGNMENT_METHODS.DB_TRANSACTION_ISOLATION
        ),
        self_handler_tags=["_default_"],
        handler_tags=["_default_"],
    )

    stop_queue.poll()
    assert stop_queue.states(job) == ("deleting", "running")
    grabber.grab_unhandled_items()
    stop_queue.poll()
    assert stop_queue.states(job) == ("deleted", "discarded")


@pytest.mark.parametrize("locked", [model.Job, model.Dataset, model.HistoryDatasetAssociation])
def test_stop_queue_skips_jobs_locked_by_another_transaction(stop_queue, locked):
    """A finishing job holds these locks, and waiting for it would keep the other jobs of the batch locked."""
    busy, other = (stop_queue.job(job_runner_name=None) for _ in range(2))
    output = stop_queue.app.model.context.get(model.Job, busy).output_datasets[0].dataset
    locked_id = {
        model.Job: busy,
        model.Dataset: output.dataset_id,
        model.HistoryDatasetAssociation: output.id,
    }[locked]
    stop_queue.app.model.context.remove()

    with stop_queue.app.model.engine.begin() as conn:
        conn.execute(select(locked.id).where(locked.id == locked_id).with_for_update()).all()
        stop_queue.poll()
        assert stop_queue.states(other) == ("deleted", "discarded")
    assert stop_queue.states(busy) == ("deleting", "running")
    stop_queue.poll()
    assert stop_queue.states(busy) == ("deleted", "discarded")


def test_finishing_job_keeps_its_outputs(stop_queue):
    """A job that finishes while the stop queue looks at it isn't deleted afterwards."""
    job = stop_queue.job()
    with stop_queue.app.model.engine.begin() as conn:
        conn.execute(update(model.Job).where(model.Job.id == job).values(state="ok"))
        assert stop_queue.poll() == []
    assert stop_queue.poll() == []
    assert stop_queue.states(job) == ("ok", "running")


def test_cancelling_an_invocation_skips_locked_jobs(stop_queue):
    """Waiting for a busy job would keep the other jobs locked."""
    busy, other = stop_queue.job(state="running"), stop_queue.job(state="new")
    session = stop_queue.app.model.context
    workflow = model.Workflow()
    workflow.stored_workflow = model.StoredWorkflow(user=session.get(model.User, stop_queue.user_id))
    invocation = model.WorkflowInvocation()
    invocation.workflow = workflow
    for index, job_id in enumerate((busy, other)):
        step = model.WorkflowStep()
        step.order_index = index
        step.type = "tool"
        workflow.steps.append(step)
        invocation_step = model.WorkflowInvocationStep()
        invocation_step.workflow_step = step
        invocation_step.job = session.get(model.Job, job_id)
        invocation.steps.append(invocation_step)
    session.add(invocation)
    session.commit()

    with stop_queue.app.model.engine.begin() as conn:
        conn.execute(select(model.Job.id).where(model.Job.id == busy).with_for_update()).all()
        assert invocation.cancel_invocation_steps(supports_skip_locked=True) is False
        session.commit()
        assert stop_queue.states(other)[0] == "deleting"
    assert stop_queue.states(busy)[0] == "running"
    assert invocation.cancel_invocation_steps(supports_skip_locked=True) is True
    session.commit()
    assert stop_queue.states(busy)[0] == "deleting"
