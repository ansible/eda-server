#  Copyright 2026 Red Hat, Inc.
#
#  Licensed under the Apache License, Version 2.0 (the "License");
#  you may not use this file except in compliance with the License.
#  You may obtain a copy of the License at
#
#      http://www.apache.org/licenses/LICENSE-2.0

import signal
from datetime import datetime, timezone
from unittest import mock
from zlib import crc32

import psycopg
import pytest
from dispatcherd.worker.exceptions import DispatcherCancel
from django.core.management.base import CommandError
from django.db import connection

from aap_eda.core import models
from aap_eda.core.utils.delete_log_util import LogPurgeError
from aap_eda.tasks.management import (
    LOG_PURGE_TASK_TIMEOUT_SECONDS,
    _aap_eda_manage,
    submit_log_purge,
)


@pytest.mark.django_db
def test_submit_log_purge_uses_default_queue_uuid_and_purge_timeout():
    job_id = "712beb16-b7dd-40c9-aa29-a7f734376c7a"
    with (
        mock.patch("aap_eda.tasks.management.uuid4", return_value=job_id),
        mock.patch(
            "aap_eda.tasks.management.submit_task",
            return_value=({"uuid": job_id}, "default"),
        ) as submit_task,
    ):
        assert (
            submit_log_purge(
                retention_duration="P1M",
                audit_trail=True,
                activation_ids=[9],
            )
            == job_id
        )

    (task,) = submit_task.call_args.args
    assert task is _aap_eda_manage
    assert submit_task.call_args.kwargs == {
        "args": (
            job_id,
            "purge_log_records",
            {
                "retention_duration": "P1M",
                "audit_trail": True,
                "activation-ids": [9],
                "internal-job-uuid": job_id,
            },
        ),
        "queue": "default",
        "timeout": LOG_PURGE_TASK_TIMEOUT_SECONDS,
        "uuid": job_id,
    }


@pytest.mark.django_db
def test_submit_log_purge_forwards_scope_when_audit_is_disabled():
    job_id = "712beb16-b7dd-40c9-aa29-a7f734376c7a"
    with (
        mock.patch("aap_eda.tasks.management.uuid4", return_value=job_id),
        mock.patch(
            "aap_eda.tasks.management.submit_task",
            return_value=({"uuid": job_id}, "default"),
        ) as submit_task,
    ):
        submit_log_purge(
            before_date="2020-01-01",
            audit_trail=False,
            activation_ids=[9],
        )

    assert submit_task.call_args.kwargs["args"][2] == {
        "date": "2020-01-01",
        "audit_trail": False,
        "activation-ids": [9],
        "internal-job-uuid": job_id,
    }


@pytest.mark.django_db
def test_submitted_purge_all_logs_uses_same_command_and_job_id(
    default_activation_instance, new_activation_instance
):
    prior_recorded_at = datetime(2024, 2, 1, tzinfo=timezone.utc)
    models.RulebookProcessLog.objects.create(
        activation_instance=default_activation_instance,
        log=(
            "Purged 1 log record older than 2024-01-01 00:00:00 UTC. "
            "[Recorded at: 2024-02-01 00:00:00 UTC]"
        ),
        log_timestamp=int(prior_recorded_at.timestamp()),
        log_created_at=prior_recorded_at,
    )
    models.RulebookProcessLog.objects.create(
        activation_instance=default_activation_instance,
        log="current log",
        log_timestamp=9999999999,
    )
    models.RulebookProcessLog.objects.create(
        activation_instance=new_activation_instance,
        log="another log",
        log_timestamp=1,
    )
    job_id = "712beb16-b7dd-40c9-aa29-a7f734376c7a"
    with (
        mock.patch("aap_eda.tasks.management.uuid4", return_value=job_id),
        mock.patch(
            "aap_eda.tasks.management.submit_task",
            return_value=({"uuid": job_id}, "default"),
        ) as submit_task,
    ):
        assert submit_log_purge(purge_all_logs=True) == job_id

    worker_args = submit_task.call_args.kwargs["args"]
    assert worker_args[2] == {
        "audit_trail": True,
        "purge-all-logs": True,
        "internal-job-uuid": job_id,
    }
    result = _aap_eda_manage(*worker_args)

    assert result["status"] == "completed"
    assert result["deleted"] == 3
    markers = models.RulebookProcessLog.objects.all()
    assert markers.count() == 2
    assert all(f"Purge Job ID: {job_id}" in marker.log for marker in markers)
    assert all(marker.log_created_at is not None for marker in markers)


@pytest.mark.django_db
def test_worker_invokes_purge_command_and_returns_deleted_count(
    default_activation_instance,
    new_activation_instance,
):
    selected_log = models.RulebookProcessLog.objects.create(
        log="selected worker log",
        activation_instance=default_activation_instance,
        log_timestamp=1,
    )
    retained_log = models.RulebookProcessLog.objects.create(
        log="unselected worker log",
        activation_instance=new_activation_instance,
        log_timestamp=1,
    )
    job_id = "712beb16-b7dd-40c9-aa29-a7f734376c7a"

    with mock.patch("aap_eda.tasks.management.logger.info") as log_info:
        result = _aap_eda_manage(
            job_id,
            "purge_log_records",
            {
                "date": "1970-01-02",
                "audit_trail": True,
                "activation-ids": [default_activation_instance.activation_id],
                "internal-job-uuid": job_id,
            },
        )

    assert result == {
        "job_id": job_id,
        "command": "purge_log_records",
        "status": "completed",
        "deleted": 1,
    }
    assert not models.RulebookProcessLog.objects.filter(
        pk=selected_log.pk
    ).exists()
    assert models.RulebookProcessLog.objects.filter(
        pk=retained_log.pk
    ).exists()
    markers = models.RulebookProcessLog.objects.filter(
        activation_instance=default_activation_instance,
        log__startswith="Purged ",
    )
    assert markers.count() == 1
    assert "Purged 1 log record older than" in markers.get().log
    assert f"Purge Job ID: {job_id}" in markers.get().log
    assert not models.RulebookProcessLog.objects.filter(
        activation_instance=new_activation_instance,
        log__startswith="Purged ",
    ).exists()
    assert any(
        call.args[0].startswith("Log purge finished")
        and call.args[1:] == (job_id, "completed", 1)
        for call in log_info.call_args_list
    )


@pytest.mark.django_db
def test_worker_valid_cutoff_without_matching_logs_reports_no_op(
    default_activation_instance,
):
    models.RulebookProcessLog.objects.create(
        log="retained",
        activation_instance=default_activation_instance,
        log_timestamp=1,
    )
    with mock.patch("aap_eda.tasks.management.logger.info") as log_info:
        result = _aap_eda_manage(
            "no-op-job", "purge_log_records", {"date": "1970-01-01"}
        )

    assert result == {
        "job_id": "no-op-job",
        "command": "purge_log_records",
        "status": "no-op",
        "deleted": 0,
    }
    assert models.RulebookProcessLog.objects.filter(log="retained").exists()
    assert models.RulebookProcessLog.objects.count() == 1
    assert any(
        call.args[0].startswith("Log purge finished")
        and call.args[1:] == ("no-op-job", "no-op", 0)
        for call in log_info.call_args_list
    )


@pytest.mark.django_db
def test_worker_rejects_missing_cutoff_without_deleting(
    default_activation_instance,
):
    log = models.RulebookProcessLog.objects.create(
        log="retained",
        activation_instance=default_activation_instance,
        log_timestamp=1,
    )
    with pytest.raises(CommandError, match="Exactly one"):
        _aap_eda_manage("missing-cutoff", "purge_log_records", {})

    assert models.RulebookProcessLog.objects.filter(pk=log.pk).exists()


@pytest.mark.django_db
def test_worker_lock_contention_skips_non_purge_commands():
    class NotAcquired:
        def __enter__(self):
            return False

        def __exit__(self, exc_type, exc, traceback):
            return False

    with (
        mock.patch(
            "aap_eda.tasks.management.advisory_lock",
            return_value=NotAcquired(),
        ),
        mock.patch("aap_eda.tasks.management.call_command") as call_command,
        mock.patch("aap_eda.tasks.management.logger.warning") as log_warning,
    ):
        result = _aap_eda_manage("locked-job", "check", {})

    assert result["status"] == "skipped"
    assert "advisory lock" in result["reason"]
    call_command.assert_not_called()
    log_warning.assert_called_once()
    assert log_warning.call_args.args[1:] == (
        "locked-job",
        "check",
        "another task holds the advisory lock for check",
    )


@pytest.mark.django_db
@pytest.mark.parametrize(
    "failure", [CommandError("partial failure"), DispatcherCancel()]
)
def test_worker_propagates_command_and_timeout_failures(failure):
    with (
        mock.patch(
            "aap_eda.tasks.management.call_command", side_effect=failure
        ),
        mock.patch(
            "aap_eda.tasks.management.logger.exception"
        ) as log_exception,
        pytest.raises(type(failure)),
    ):
        _aap_eda_manage("failed-job", "purge_log_records", {})

    log_exception.assert_called_once()
    assert log_exception.call_args.args[0].startswith(
        "Management command failed"
    )
    assert log_exception.call_args.args[1] == "failed-job"


@pytest.mark.django_db
def test_worker_logs_committed_partial_count_on_purge_failure():
    failure = CommandError("later batch failed")
    failure.__cause__ = LogPurgeError("later batch failed", 1000)
    with (
        mock.patch(
            "aap_eda.tasks.management.call_command", side_effect=failure
        ),
        mock.patch(
            "aap_eda.tasks.management.logger.exception"
        ) as log_exception,
        pytest.raises(CommandError),
    ):
        _aap_eda_manage(
            "partial-job", "purge_log_records", {"date": "2020-01-01"}
        )

    assert "status=failed deleted_count=%d" in log_exception.call_args.args[0]
    assert log_exception.call_args.args[1:] == (
        "partial-job",
        "purge_log_records",
        1000,
    )


@pytest.mark.django_db
def test_worker_keeps_generic_management_command_scope():
    with mock.patch(
        "aap_eda.tasks.management.call_command", return_value="finished"
    ) as call_command:
        result = _aap_eda_manage("generic-job", "check", {"deploy": True})

    assert result == {
        "job_id": "generic-job",
        "command": "check",
        "status": "completed",
    }
    call_command.assert_called_once_with("check", no_color=True, deploy=True)


@pytest.mark.django_db
def test_worker_waits_for_lock_for_log_purge():
    with (
        mock.patch("aap_eda.tasks.management.advisory_lock") as lock,
        mock.patch(
            "aap_eda.tasks.management.call_command",
            return_value="Purged 0 log records",
        ),
    ):
        lock.return_value.__enter__.return_value = True
        _aap_eda_manage("purge-job", "purge_log_records", {})

    lock.assert_called_once_with("purge_log_records", wait=True)


@pytest.mark.django_db
def test_worker_logs_failure_while_waiting_for_lock():
    with (
        mock.patch("aap_eda.tasks.management.advisory_lock") as lock,
        mock.patch("aap_eda.tasks.management.call_command") as call_command,
        mock.patch(
            "aap_eda.tasks.management.logger.exception"
        ) as log_exception,
    ):
        lock.return_value.__enter__.side_effect = DispatcherCancel()
        with pytest.raises(DispatcherCancel):
            _aap_eda_manage("wait-job", "purge_log_records", {})

    call_command.assert_not_called()
    log_exception.assert_called_once()
    assert log_exception.call_args.args[1:] == (
        "wait-job",
        "purge_log_records",
    )
    assert "waiting for lock" in log_exception.call_args.args[0]


def test_failed_lock_wait_cleanup_keeps_original_exception():
    with (
        mock.patch("aap_eda.tasks.management.advisory_lock") as lock,
        mock.patch("aap_eda.tasks.management.connection") as db,
        mock.patch("aap_eda.tasks.management.logger") as logger,
    ):
        lock.return_value.__enter__.side_effect = DispatcherCancel()
        db.connection.info.transaction_status = (
            psycopg.pq.TransactionStatus.ACTIVE
        )
        db.connection.cancel_safe.side_effect = psycopg.OperationalError()
        db.close.side_effect = psycopg.OperationalError()
        with pytest.raises(DispatcherCancel):
            _aap_eda_manage("wait-job", "purge_log_records", {})

    assert logger.warning.call_count == 2
    logger.exception.assert_called_once()


def _purge_lock_id() -> int:
    # same crc32 mapping advisory_lock applies to string lock ids
    pos = crc32(b"purge_log_records")
    lock_id = (2**31 - 1) & pos
    if pos & 2**31:
        lock_id -= 2**31
    return lock_id


@pytest.mark.django_db(transaction=True)
def test_cancel_while_waiting_for_lock_does_not_orphan_lock_request():
    db = connection.settings_dict
    conninfo = {
        "host": db["HOST"],
        "port": db["PORT"],
        "dbname": db["NAME"],
        "user": db["USER"],
        "password": db["PASSWORD"],
        "autocommit": True,
    }
    lock_id = _purge_lock_id()

    def cancel(*_):
        # dispatcherd's worker SIGUSR1 handler raises the same exception
        raise DispatcherCancel

    with (
        psycopg.connect(**conninfo) as holder,
        psycopg.connect(**conninfo) as observer,
    ):
        holder.execute("SELECT pg_advisory_lock(%s)", (lock_id,))
        previous = signal.signal(signal.SIGALRM, cancel)
        signal.setitimer(signal.ITIMER_REAL, 0.5)
        try:
            with pytest.raises(DispatcherCancel):
                _aap_eda_manage("wait-job", "purge_log_records", {})
        finally:
            signal.setitimer(signal.ITIMER_REAL, 0)
            signal.signal(signal.SIGALRM, previous)

        holder.execute("SELECT pg_advisory_unlock(%s)", (lock_id,))
        # an orphaned waiter would be granted the lock at unlock time
        assert observer.execute(
            "SELECT pg_try_advisory_lock(%s)", (lock_id,)
        ).fetchone()[0]


@pytest.mark.django_db
def test_submit_log_purge_forwards_instance_ids():
    job_id = "712beb16-b7dd-40c9-aa29-a7f734376c7a"
    with (
        mock.patch("aap_eda.tasks.management.uuid4", return_value=job_id),
        mock.patch(
            "aap_eda.tasks.management.submit_task",
            return_value=({"uuid": job_id}, "default"),
        ) as submit_task,
    ):
        submit_log_purge(activation_instance_ids=[7], purge_all_logs=True)

    assert submit_task.call_args.kwargs["args"][2] == {
        "audit_trail": True,
        "activation-instance-ids": [7],
        "purge-all-logs": True,
        "internal-job-uuid": job_id,
    }
