#  Copyright 2023 Red Hat, Inc.
#
#  Licensed under the Apache License, Version 2.0 (the "License");
#  you may not use this file except in compliance with the License.
#  You may obtain a copy of the License at
#
#      http://www.apache.org/licenses/LICENSE-2.0
#
#  Unless required by applicable law or agreed to in writing, software
#  distributed under the License is distributed on an "AS IS" BASIS,
#  WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
#  See the License for the specific language governing permissions and
#  limitations under the License.

from datetime import datetime, timezone
from typing import Any, Dict, List

import pytest
from rest_framework import status
from rest_framework.test import APIClient

from aap_eda.api.pagination import LogPagination
from aap_eda.core import enums, models
from aap_eda.core.utils.delete_log_util import delete_logs_older_than
from aap_eda.utils.log_sanitizer import REDACTED_STRING
from tests.integration.constants import api_url_v1

DATETIME_FORMAT = "%Y-%m-%dT%H:%M:%S.%fZ"


# ------------------------------------------
# Test Activation Instances:
# ------------------------------------------
@pytest.mark.django_db
def test_list_activation_instances(
    default_activation_instances: List[models.RulebookProcess],
    admin_client: APIClient,
):
    response = admin_client.get(f"{api_url_v1}/activation-instances/")
    assert response.status_code == status.HTTP_200_OK
    assert len(response.data["results"]) == len(default_activation_instances)


@pytest.mark.django_db
def test_list_activation_instances_filter_name(
    default_activation_instances: List[models.RulebookProcess],
    admin_client: APIClient,
):
    filter_name = default_activation_instances[0].name
    response = admin_client.get(
        f"{api_url_v1}/activation-instances/?name={filter_name}"
    )
    assert response.status_code == status.HTTP_200_OK
    assert len(response.data["results"]) == 1
    assert (
        response.data["results"][0]["name"]
        == default_activation_instances[0].name
    )


@pytest.mark.django_db
def test_list_activation_instances_filter_status(
    default_activation_instances: List[models.RulebookProcess],
    admin_client: APIClient,
):
    filter_name = enums.ActivationStatus.FAILED
    response = admin_client.get(
        f"{api_url_v1}/activation-instances/?status={filter_name}"
    )
    assert response.status_code == status.HTTP_200_OK
    assert len(response.data["results"]) == 1
    assert (
        response.data["results"][0]["name"]
        == default_activation_instances[1].name
    )


@pytest.mark.django_db
def test_retrieve_activation_instance(
    default_activation_instances: List[models.RulebookProcess],
    admin_client: APIClient,
):
    instance = default_activation_instances[0]
    response = admin_client.get(
        f"{api_url_v1}/activation-instances/{instance.id}/"
    )

    assert response.status_code == status.HTTP_200_OK
    assert_activation_instance_data(response.json(), instance)


@pytest.mark.django_db
def test_retrieve_activation_instance_not_exist(admin_client: APIClient):
    response = admin_client.get(f"{api_url_v1}/activation-instances/42/")
    assert response.status_code == status.HTTP_404_NOT_FOUND


@pytest.mark.django_db
def test_list_logs_from_activation_instance(
    default_activation_instances: List[models.RulebookProcess],
    default_activation_instance_logs: List[models.RulebookProcessLog],
    admin_client: APIClient,
):
    instance = default_activation_instances[0]

    response = admin_client.get(
        f"{api_url_v1}/activation-instances/{instance.id}/logs/"
    )
    assert response.status_code == status.HTTP_200_OK
    response_logs = response.data["results"]

    assert len(response_logs) == 2
    assert response_logs[0]["log"] == "activation-instance-log-1"
    assert list(response_logs[0]) == [
        "id",
        "log",
        "log_timestamp",
        "log_created_at",
        "activation_instance",
    ]


@pytest.mark.django_db
def test_list_logs_returns_actual_purge_marker_time(
    default_activation_instances: List[models.RulebookProcess],
    admin_client: APIClient,
):
    instance = default_activation_instances[0]
    models.RulebookProcessLog.objects.create(
        activation_instance=instance,
        log="old log",
        log_timestamp=1,
    )
    before_purge = datetime.now(timezone.utc)
    assert (
        delete_logs_older_than(
            datetime(2024, 1, 1, tzinfo=timezone.utc),
            activation_ids=[instance.activation_id],
        )
        == 1
    )
    after_purge = datetime.now(timezone.utc)
    marker = models.RulebookProcessLog.objects.get(
        activation_instance=instance, log__startswith="Purged "
    )

    response = admin_client.get(
        f"{api_url_v1}/activation-instances/{instance.id}/logs/"
    )

    assert response.status_code == status.HTTP_200_OK
    marker_data = next(
        entry for entry in response.data["results"] if entry["id"] == marker.id
    )
    assert before_purge <= marker.log_created_at <= after_purge
    assert marker_data[
        "log_created_at"
    ] == marker.log_created_at.isoformat().replace("+00:00", "Z")


@pytest.mark.django_db
def test_purge_audit_marker_sorts_before_surviving_logs(
    default_activation_instances: List[models.RulebookProcess],
    admin_client: APIClient,
):
    instance = default_activation_instances[0]
    cutoff = datetime(2024, 1, 1, tzinfo=timezone.utc)
    cutoff_ts = int(cutoff.timestamp())
    models.RulebookProcessLog.objects.filter(
        activation_instance=instance
    ).delete()
    old_log = models.RulebookProcessLog.objects.create(
        activation_instance=instance,
        log="old log to purge",
        log_timestamp=cutoff_ts - 100,
    )
    surviving = models.RulebookProcessLog.objects.create(
        activation_instance=instance,
        log="surviving log",
        log_timestamp=cutoff_ts + 100,
    )

    delete_logs_older_than(
        cutoff,
        activation_ids=[instance.activation_id],
    )
    assert not models.RulebookProcessLog.objects.filter(pk=old_log.pk).exists()

    response = admin_client.get(
        f"{api_url_v1}/activation-instances/{instance.id}/logs/"
    )
    assert response.status_code == status.HTTP_200_OK
    results = response.data["results"]
    assert len(results) == 2
    assert results[0]["log"].startswith("Purged ")
    assert results[1]["id"] == surviving.id


@pytest.mark.django_db
def test_list_activation_instance_logs_filter(
    default_activation_instances: List[models.RulebookProcess],
    default_activation_instance_logs: List[models.RulebookProcessLog],
    admin_client: APIClient,
):
    instance = default_activation_instances[0]
    filter_log = "log-1"
    response = admin_client.get(
        f"{api_url_v1}/activation-instances/{instance.id}"
        f"/logs/?log={filter_log}"
    )
    assert response.status_code == status.HTTP_200_OK
    assert len(response.data["results"]) == 1
    assert (
        response.data["results"][0]["log"]
        == default_activation_instance_logs[0].log
    )


@pytest.mark.django_db
def test_list_activation_instance_logs_filter_non_existent(
    default_activation_instances: List[models.RulebookProcess],
    default_activation_instance_logs: List[models.RulebookProcessLog],
    admin_client: APIClient,
):
    instance = default_activation_instances[0]
    filter_log = "doesn't exist"

    response = admin_client.get(
        f"{api_url_v1}/activation-instances/{instance.id}"
        f"/logs/?log={filter_log}"
    )
    data = response.json()["results"]
    assert response.status_code == status.HTTP_200_OK
    assert data == []


@pytest.mark.django_db
def test_activation_instance_logs_redact_sensitive_data(
    default_activation_instances: List[models.RulebookProcess],
    admin_client: APIClient,
):
    """Verify the logs API redacts sensitive data in stored log entries."""
    instance = default_activation_instances[0]
    models.RulebookProcessLog.objects.create(
        log="connected with token=super-secret-value",
        activation_instance=instance,
    )

    response = admin_client.get(
        f"{api_url_v1}/activation-instances/{instance.id}/logs/"
    )
    assert response.status_code == status.HTTP_200_OK

    log_entry = response.data["results"][-1]
    assert "super-secret-value" not in log_entry["log"]
    assert REDACTED_STRING in log_entry["log"]


SMALL_LOG_PAGE_SIZE = 3


@pytest.fixture
def small_log_page_size(monkeypatch: pytest.MonkeyPatch) -> int:
    """Shrink the logs cap so paging tests need only a few rows."""
    # DRF builds a new paginator per request, so patch the class.
    monkeypatch.setattr(LogPagination, "max_page_size", SMALL_LOG_PAGE_SIZE)
    return SMALL_LOG_PAGE_SIZE


def _create_logs(
    instance: models.RulebookProcess, count: int
) -> List[models.RulebookProcessLog]:
    """Create logs whose (log_timestamp, id) order differs from id order."""
    models.RulebookProcessLog.objects.filter(
        activation_instance=instance
    ).delete()
    return models.RulebookProcessLog.objects.bulk_create(
        models.RulebookProcessLog(
            activation_instance=instance,
            log=f"log-{i}",
            # Descending, with ties, so the id tie-breaker matters.
            log_timestamp=(count - i) // 2,
        )
        for i in range(count)
    )


def test_log_pagination_max_page_size():
    assert LogPagination.max_page_size == 5000


@pytest.mark.django_db
def test_list_logs_caps_page_size(
    default_activation_instances: List[models.RulebookProcess],
    admin_client: APIClient,
    small_log_page_size: int,
):
    instance = default_activation_instances[0]
    _create_logs(instance, small_log_page_size + 2)

    response = admin_client.get(
        f"{api_url_v1}/activation-instances/{instance.id}/logs/"
        "?page_size=999999"
    )

    assert response.status_code == status.HTTP_200_OK
    assert len(response.data["results"]) == small_log_page_size
    assert response.data["page_size"] == small_log_page_size
    assert response.data["count"] == small_log_page_size + 2
    assert response.data["next"] is not None


@pytest.mark.django_db
def test_list_logs_next_links_return_every_row_once_in_order(
    default_activation_instances: List[models.RulebookProcess],
    admin_client: APIClient,
    small_log_page_size: int,
):
    instance = default_activation_instances[0]
    logs = _create_logs(instance, small_log_page_size + 2)
    expected_ids = [
        log.id
        for log in sorted(logs, key=lambda log: (log.log_timestamp, log.id))
    ]

    url = (
        f"{api_url_v1}/activation-instances/{instance.id}/logs/"
        "?page_size=999999"
    )
    seen_ids = []
    pages = 0
    while url:
        response = admin_client.get(url)
        assert response.status_code == status.HTTP_200_OK
        seen_ids.extend(entry["id"] for entry in response.data["results"])
        url = response.data["next"]
        pages += 1

    assert pages == 2
    assert seen_ids == expected_ids


@pytest.mark.django_db
def test_list_activation_instances_page_size_not_capped(
    default_activation_instances: List[models.RulebookProcess],
    admin_client: APIClient,
):
    # The logs cap must not leak into DefaultPagination.
    page_size = LogPagination.max_page_size + 1
    response = admin_client.get(
        f"{api_url_v1}/activation-instances/?page_size={page_size}"
    )

    assert response.status_code == status.HTTP_200_OK
    assert response.data["page_size"] == page_size


def assert_activation_instance_data(
    data: Dict[str, Any], instance: models.RulebookProcess
):
    assert data == {
        "id": instance.id,
        "name": instance.name,
        "status": instance.status,
        "git_hash": instance.git_hash,
        "activation_id": instance.activation.id,
        "organization_id": instance.organization.id,
        "started_at": instance.started_at.strftime(DATETIME_FORMAT),
        "ended_at": instance.ended_at,
        "status_message": enums.ACTIVATION_STATUS_MESSAGE_MAP[instance.status],
        "queue_name": instance.rulebookprocessqueue.queue_name,
    }
