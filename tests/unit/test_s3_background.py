"""apps.s3.background and the run_worker command: background work in the web process or the worker."""

import threading
import uuid
from unittest.mock import patch

import pytest
from django.core.management import call_command
from django.utils import timezone

from apps.s3 import background, cng_lite
from apps.s3.models import BackgroundTask, CngLiteJob, CngLiteJobStatus

pytestmark = pytest.mark.django_db

calls = []


@background.task
def record(*args):
    calls.append(args)


@background.task
def explode():
    raise OSError("disk full")


def not_a_task(*args):
    calls.append(args)


class Inline:
    """threading.Thread, run there and then."""

    def __init__(self, target, args=(), kwargs=None, daemon=None):
        self.target, self.args, self.kwargs = target, args, kwargs or {}

    def start(self):
        self.target(*self.args, **self.kwargs)


@pytest.fixture(autouse=True)
def fresh(monkeypatch):
    calls.clear()
    monkeypatch.setattr(background, "_in_worker", False)
    with patch("apps.s3.background.close_old_connections"):
        yield


@pytest.fixture
def worker_mode(settings):
    settings.CLOUDBENCH_BACKGROUND = "worker"


def test_inline_it_starts_a_thread(settings):
    settings.CLOUDBENCH_BACKGROUND = "inline"
    with patch("apps.s3.background.threading.Thread") as thread:
        background.start(record, "a", 1)

    thread.assert_called_once_with(target=record, args=("a", 1), daemon=True)
    thread.return_value.start.assert_called_once()
    assert not BackgroundTask.objects.exists()


def test_with_a_worker_it_saves_a_task_instead(worker_mode):
    job_id = uuid.uuid4()
    with patch("apps.s3.background.threading.Thread") as thread:
        background.start(record, job_id, "cancelled")

    thread.assert_not_called()
    task = BackgroundTask.objects.get()
    assert task.name == "tests.unit.test_s3_background.record"
    assert task.args == [str(job_id), "cancelled"]
    assert task.started_at is None


def test_only_a_background_task_is_saved(worker_mode):
    with pytest.raises(ValueError, match="isn't a background task"):
        background.start(not_a_task, 1)
    assert not BackgroundTask.objects.exists()


def test_the_worker_runs_what_it_starts_itself(worker_mode):
    background.become_worker()
    with patch("apps.s3.background.threading.Thread") as thread:
        background.start(record, 1)

    thread.assert_called_once_with(target=record, args=(1,), daemon=True)
    assert not BackgroundTask.objects.exists()


def test_the_worker_runs_each_waiting_task_once_then_deletes_it(worker_mode):
    background.start(record, "first")
    background.start(record, "second")
    with patch("apps.s3.background.threading.Thread", Inline):
        assert background.run_waiting() == 2
        assert background.run_waiting() == 0

    assert calls == [("first",), ("second",)]
    assert not BackgroundTask.objects.exists()


def test_a_task_already_claimed_isnt_run_again():
    BackgroundTask.objects.create(
        name="tests.unit.test_s3_background.record", args=["x"], started_at=timezone.now()
    )
    with patch("apps.s3.background.threading.Thread", Inline):
        assert background.run_waiting() == 0
    assert calls == []


def test_a_task_that_fails_is_deleted_too(worker_mode):
    background.start(explode)
    with patch("apps.s3.background.threading.Thread", Inline):
        background.run_waiting()
    assert not BackgroundTask.objects.exists()


def test_a_name_that_isnt_a_background_task_isnt_run():
    BackgroundTask.objects.create(name="tests.unit.test_s3_background.not_a_task", args=["x"])
    BackgroundTask.objects.create(name="os.system", args=["true"])
    with (
        patch("apps.s3.background.threading.Thread", Inline),
        patch("os.system", spec=["__call__"]) as system,
    ):
        background.run_waiting()

    assert calls == []
    system.assert_not_called()
    assert not BackgroundTask.objects.exists()


def test_dropping_the_interrupted_keeps_the_waiting():
    BackgroundTask.objects.create(name="x.claimed", started_at=timezone.now())
    waiting = BackgroundTask.objects.create(name="x.waiting")

    assert background.drop_interrupted() == 1
    assert list(BackgroundTask.objects.all()) == [waiting]


def test_a_key_is_held_by_one_thread_at_a_time():
    seen = []

    def other():
        with background.exclusive("job") as free:
            seen.append(free)

    with background.exclusive("job") as free:
        assert free
        with background.exclusive("job", "other") as again:
            assert again
        thread = threading.Thread(target=other)
        thread.start()
        thread.join()
    thread = threading.Thread(target=other)
    thread.start()
    thread.join()

    assert seen == [False, True]


def test_holding_again_in_the_same_thread_keeps_it_held():
    seen = []

    def other():
        with background.exclusive("job") as free:
            seen.append(free)

    with background.exclusive("job"):
        with background.exclusive("job"):
            pass
        thread = threading.Thread(target=other)
        thread.start()
        thread.join()

    assert seen == [False]


@pytest.fixture
def job(django_user_model):
    owner = django_user_model.objects.create(username="worker-owner")
    return CngLiteJob.objects.create(
        kind="cog",
        owner=owner,
        bucket="data",
        source_name="a.tif",
        input_size=1,
        output_key="a",
    )


def test_a_conversion_already_over_isnt_run(job):
    CngLiteJob.objects.filter(pk=job.pk).update(status=CngLiteJobStatus.COMPLETED)
    with (
        patch("apps.s3.cng_lite.close_old_connections"),
        patch("apps.s3.cng_lite.CNGProcessingClient.run") as run,
    ):
        cng_lite.run_conversion(str(job.pk))

    run.assert_not_called()
    job.refresh_from_db()
    assert job.status == CngLiteJobStatus.COMPLETED


def test_a_conversion_running_in_another_thread_isnt_run_again(job):
    held, release = threading.Event(), threading.Event()

    def running():
        with background.exclusive(job.pk):
            held.set()
            release.wait(5)

    thread = threading.Thread(target=running)
    thread.start()
    held.wait(5)
    try:
        with (
            patch("apps.s3.cng_lite.close_old_connections"),
            patch("apps.s3.cng_lite.CNGProcessingClient.run") as run,
        ):
            cng_lite.run_conversion(str(job.pk))
            cng_lite.resume_interrupted_conversions()
    finally:
        release.set()
        thread.join()

    run.assert_not_called()


def test_resume_leaves_a_job_the_worker_has_a_task_for(job):
    with patch("apps.s3.cng_lite.CNGProcessingClient.run") as run:
        cng_lite.resume_interrupted_conversions(skip={str(job.pk)})
    run.assert_not_called()

    with patch("apps.s3.cng_lite.CNGProcessingClient.run") as run:
        cng_lite.resume_interrupted_conversions()
    run.assert_called_once()


def test_resume_leaves_a_job_finished_since_it_was_listed(job):
    later = CngLiteJob.objects.create(
        kind="cog",
        owner=job.owner,
        bucket="data",
        source_name="b.tif",
        input_size=1,
        output_key="b",
    )
    ran = []

    def run(client):
        ran.append(client.job.pk)
        CngLiteJob.objects.filter(pk=later.pk).update(status=CngLiteJobStatus.COMPLETED)

    with patch("apps.s3.cng_lite.CNGProcessingClient.run", autospec=True, side_effect=run):
        assert cng_lite.resume_interrupted_conversions() == 2

    assert ran == [job.pk]


def test_the_worker_drops_the_interrupted_resumes_and_runs_the_waiting(worker_mode, job):
    other = CngLiteJob.objects.create(
        kind="cog",
        owner=job.owner,
        bucket="data",
        source_name="b.tif",
        input_size=1,
        output_key="b",
    )
    BackgroundTask.objects.create(
        name="tests.unit.test_s3_background.record",
        args=["interrupted"],
        started_at=timezone.now(),
    )
    BackgroundTask.objects.create(name="tests.unit.test_s3_background.record", args=[str(other.pk)])
    resumed = []

    with (
        patch("apps.s3.management.commands.run_worker.threading.Thread", Inline),
        patch("apps.s3.management.commands.run_worker.signal.signal"),
        patch("apps.s3.management.commands.run_worker.close_old_connections"),
        patch("apps.s3.management.commands.run_worker.call_command") as sweep,
        patch(
            "apps.s3.management.commands.run_worker.resume_interrupted_conversions",
            side_effect=lambda skip: resumed.append(skip) or 1,
        ),
        patch("apps.s3.management.commands.run_worker.resume_batches", return_value=0),
        patch("apps.s3.management.commands.run_worker.time.sleep", side_effect=KeyboardInterrupt),
        patch("apps.s3.background.threading.Thread", Inline),
        pytest.raises(KeyboardInterrupt),
    ):
        call_command("run_worker", "--sweep-every", "30")

    assert resumed == [{str(other.pk)}]
    sweep.assert_called_once_with("sweep_conversions", every=30)
    assert calls == [(str(other.pk),)]
    assert not BackgroundTask.objects.exists()
