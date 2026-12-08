import asyncio
import base64
import logging
import uuid
from datetime import datetime
from typing import Generator
from unittest import mock
from unittest.mock import patch

import pytest
import pytest_asyncio
from channels.db import database_sync_to_async
from channels.testing import WebsocketCommunicator
from django.core.exceptions import ObjectDoesNotExist
from django.utils import timezone
from pydantic import ValidationError

from aap_eda.core import enums, models
from aap_eda.core.models.activation import ActivationStatus
from aap_eda.services.activation.activation_manager import ActivationManager
from aap_eda.services.auth import create_jwt_token
from aap_eda.wsapi.consumers import AnsibleRulebookConsumer, logger

# TODO(doston): this test module needs a whole refactor to use already
# existing fixtures over from API conftest.py instead of creating new objects
# keeping it to minimum for now to pass all failing tests

TIMEOUT = 5

DATETIME_FORMAT = "%Y-%m-%dT%H:%M:%S.%fZ"

TEST_EXTRA_VAR = """
---
collections:
  - community.general
  - benthomasson.eda  # 1.3.0
"""

TEST_RULESETS = """
---
- name: hello
  hosts: localhost
  gather_facts: false
  tasks:
    - debug:
        msg: hello
"""

DUMMY_UUID = "8472ff2c-6045-4418-8d4e-46f6cffc8557"
DUMMY_UUID2 = "8472ff2c-6045-4418-8d4e-46f6cfffffff"

AAP_INPUTS = {
    "host": "https://eda_controller_url",
    "username": "adam",
    "password": "secret",
    "oauth_token": "",
    "verify_ssl": False,
}


@pytest.fixture
def eda_caplog(caplog_factory):
    return caplog_factory(logger)


@pytest.mark.django_db(transaction=True)
async def test_handle_workers_without_credentials(
    ws_communicator: WebsocketCommunicator,
    default_organization: models.Organization,
    preseed_credential_types,
):
    rulebook_process_with_extra_var = await _prepare_db_data(
        default_organization
    )
    rulebook_process_without_extra_var = (
        await _prepare_activation_instance_without_extra_var(
            default_organization
        )
    )
    rulebook_process_no_token = await _prepare_activation_instance_no_token(
        default_organization
    )

    payload = {
        "type": "Worker",
        "activation_id": rulebook_process_with_extra_var,
        "activation_instance_id": rulebook_process_with_extra_var,
    }
    await ws_communicator.send_json_to(payload)

    for type in [
        "ExtraVars",
        "Rulebook",
        "ControllerInfo",
        "EndOfResponse",
    ]:
        response = await ws_communicator.receive_json_from(timeout=TIMEOUT)
        assert response["type"] == type
        if type == "ControllerInfo":
            assert response["token"] == "XXX"

    payload = {
        "type": "Worker",
        "activation_id": rulebook_process_without_extra_var,
        "activation_instance_id": rulebook_process_without_extra_var,
    }
    await ws_communicator.send_json_to(payload)

    for type in [
        "Rulebook",
        "ControllerInfo",
        "EndOfResponse",
    ]:
        response = await ws_communicator.receive_json_from(timeout=TIMEOUT)
        assert response["type"] == type
        if type == "ControllerInfo":
            assert response["token"] == "XXX"

    payload = {
        "type": "Worker",
        "activation_id": rulebook_process_no_token,
        "activation_instance_id": rulebook_process_no_token,
    }
    await ws_communicator.send_json_to(payload)

    for type in [
        "Rulebook",
        "EndOfResponse",
    ]:
        response = await ws_communicator.receive_json_from(timeout=TIMEOUT)
        assert response["type"] == type


@pytest.mark.django_db(transaction=True)
async def test_handle_workers_with_eda_system_vault_credential(
    preseed_credential_types,
    default_organization: models.Organization,
):
    credential = await _prepare_system_vault_credential_async(
        default_organization
    )
    rulebook_process_id = await _prepare_activation_instance_with_credentials(
        default_organization,
        [credential],
    )

    # Create communicator with scoped token
    ws_communicator = await create_ws_communicator_with_token(
        rulebook_process_id
    )
    connected, _ = await ws_communicator.connect()
    assert connected

    payload = {
        "type": "Worker",
        "activation_id": rulebook_process_id,
        "activation_instance_id": rulebook_process_id,
    }
    await ws_communicator.send_json_to(payload)

    for type in [
        "Rulebook",
        "VaultCollection",
        "EndOfResponse",
    ]:
        response = await ws_communicator.receive_json_from(timeout=TIMEOUT)
        assert response["type"] == type
        if type == "VaultCollection":
            data = response["data"]
            assert len(data) == 1
            assert data[0]["type"] == "VaultPassword"
            assert data[0]["password"] == "secret"
            assert data[0]["label"] == "adam"

    await ws_communicator.disconnect()


@pytest.mark.django_db(transaction=True)
async def test_handle_workers_with_controller_info(
    preseed_credential_types,
    default_organization: models.Organization,
):
    rulebook_process_id = await _prepare_activation_with_controller_info(
        default_organization,
    )

    ws_communicator = await create_ws_communicator_with_token(
        rulebook_process_id
    )
    connected, _ = await ws_communicator.connect()
    assert connected

    payload = {
        "type": "Worker",
        "activation_id": rulebook_process_id,
        "activation_instance_id": rulebook_process_id,
    }
    await ws_communicator.send_json_to(payload)

    for type in [
        "Rulebook",
        "ControllerInfo",
        "VaultCollection",
        "EnvVars",
        "EndOfResponse",
    ]:
        response = await ws_communicator.receive_json_from(timeout=TIMEOUT)
        assert response["type"] == type
        if type == "ControllerInfo":
            assert response["url"] == AAP_INPUTS["host"]
            assert response["username"] == AAP_INPUTS["username"]
            assert response["password"] == AAP_INPUTS["password"]
            assert (response["ssl_verify"] == "yes") is AAP_INPUTS[
                "verify_ssl"
            ]
            assert response["token"] == AAP_INPUTS["oauth_token"]
        elif type == "EnvVars":
            assert response["data"].startswith("QUFQX0hPU1ROQU1FOiBodHRwczovL")

    await ws_communicator.disconnect()


@pytest.mark.django_db(transaction=True)
async def test_handle_workers_with_validation_errors(
    default_organization: models.Organization,
):
    communicator = await create_ws_communicator_with_token()
    connected, _ = await communicator.connect(timeout=3)
    assert connected

    rulebook_process_id = await _prepare_db_data(default_organization)

    payload = {
        "type": "Worker",
        "invalid_activation_id": rulebook_process_id,
    }

    with pytest.raises(ValidationError):
        await communicator.send_json_to(payload)
        await communicator.wait()


@pytest.mark.django_db(transaction=True)
async def test_handle_jobs(
    ws_communicator: WebsocketCommunicator,
    default_organization: models.Organization,
):
    rulebook_process_id = await _prepare_db_data(default_organization)

    assert (await get_job_instance_count()) == 0
    assert (await get_activation_instance_job_instance_count()) == 0

    payload = {
        "type": "Job",
        "job_id": "940730a1-8b6f-45f3-84c9-bde8f04390e0",
        "ansible_rulebook_id": rulebook_process_id,
        "name": "ansible.eda.hello",
        "ruleset": "ruleset",
        "rule": "rule",
        "hosts": "hosts",
        "action": "run_playbook",
    }

    await ws_communicator.send_json_to(payload)
    await ws_communicator.wait()

    assert (await get_job_instance_count()) == 1
    assert (await get_activation_instance_job_instance_count()) == 1


@pytest.mark.django_db(transaction=True)
async def test_handle_jobs_with_empty_name(
    ws_communicator: WebsocketCommunicator,
    default_organization: models.Organization,
):
    rulebook_process_id = await _prepare_db_data(default_organization)

    assert (await get_job_instance_count()) == 0
    assert (await get_activation_instance_job_instance_count()) == 0

    payload = {
        "type": "Job",
        "job_id": "940730a1-8b6f-45f3-84c9-bde8f04390e0",
        "ansible_rulebook_id": rulebook_process_id,
        "name": "",
        "ruleset": "ruleset",
        "rule": "rule",
        "hosts": "hosts",
        "action": "run_playbook",
    }

    await ws_communicator.send_json_to(payload)
    await ws_communicator.wait()
    expected_name = f"job-{payload['job_id']}"
    saved_job_instance = await models.JobInstance.objects.aget(
        name=expected_name
    )
    assert saved_job_instance.name == expected_name
    assert str(saved_job_instance.uuid) == payload["job_id"]
    assert (await get_activation_instance_job_instance_count()) == 1


@pytest.mark.django_db(transaction=True)
async def test_handle_events(
    ws_communicator: WebsocketCommunicator,
    default_organization: models.Organization,
):
    # Prepare activation instance to associate with job
    activation_id = await _prepare_db_data(default_organization)
    job_instance = await _prepare_job_instance()

    # Create association between activation and job for security validation
    await _create_activation_job_association(activation_id, job_instance.id)

    assert (await get_job_instance_event_count()) == 0
    payload = {
        "type": "AnsibleEvent",
        "event": {
            "event": "verbose",
            "job_id": job_instance.uuid,
            "counter": 1,
            "stdout": "the playbook is completed",
        },
    }
    await ws_communicator.send_json_to(payload)
    await ws_communicator.wait()

    assert (await get_job_instance_event_count()) == 1


@pytest.mark.parametrize(
    "created_timestamp",
    [
        pytest.param("2023-03-29T15:00:17.260803", id="naive"),
        pytest.param("2023-03-29T15:00:17.260803Z", id="utc_z_suffix"),
        pytest.param("2023-03-29T15:00:17.260803+00:00", id="utc_offset"),
        pytest.param("2023-03-29T15:00:17.260803+05:30", id="positive_offset"),
        pytest.param("2023-03-29T15:00:17.260803-04:00", id="negative_offset"),
    ],
)
@pytest.mark.django_db(transaction=True)
async def test_handle_events_with_timezone_in_created(
    ws_communicator: WebsocketCommunicator,
    created_timestamp: str,
):
    job_instance = await _prepare_job_instance()

    initial_count = await get_job_instance_event_count()
    payload = {
        "type": "AnsibleEvent",
        "event": {
            "event": "verbose",
            "job_id": job_instance.uuid,
            "counter": 1,
            "stdout": "the playbook is completed",
            "created": created_timestamp,
        },
    }
    await ws_communicator.send_json_to(payload)
    await ws_communicator.wait()

    assert (await get_job_instance_event_count()) == initial_count + 1


@pytest.mark.django_db(transaction=True)
async def test_handle_actions_multiple_firing(
    default_organization: models.Organization,
):
    rulebook_process_id = await _prepare_db_data(default_organization)
    job_instance = await _prepare_job_instance()

    ws_communicator = await create_ws_communicator_with_token(
        rulebook_process_id
    )
    connected, _ = await ws_communicator.connect()
    assert connected

    assert (await get_audit_rule_count()) == 0
    payload1 = create_action_payload(
        DUMMY_UUID,
        rulebook_process_id,
        job_instance.uuid,
        DUMMY_UUID,
        "2023-03-29T15:00:17.260803Z",
        _matching_events(),
    )
    payload2 = create_action_payload(
        DUMMY_UUID2,
        rulebook_process_id,
        job_instance.uuid,
        DUMMY_UUID,
        "2023-03-29T15:00:27.260803Z",
        _matching_events(),
    )
    await ws_communicator.send_json_to(payload1)
    await ws_communicator.send_json_to(payload2)
    await ws_communicator.wait()

    assert (await get_audit_rule_count()) == 2
    assert (await get_audit_action_count()) == 2
    assert (await get_audit_event_count()) == 4

    try:
        await ws_communicator.disconnect()
    except asyncio.CancelledError:
        pass


@pytest.mark.django_db(transaction=True)
async def test_handle_actions_with_empty_job_uuid(
    default_organization: models.Organization,
):
    rulebook_process_id = await _prepare_db_data(default_organization)

    ws_communicator = await create_ws_communicator_with_token(
        rulebook_process_id
    )
    connected, _ = await ws_communicator.connect()
    assert connected

    assert (await get_audit_rule_count()) == 0

    # job uuid is empty string
    payload = create_action_payload(
        DUMMY_UUID,
        rulebook_process_id,
        "",
        DUMMY_UUID,
        "2023-03-29T15:00:17.260803Z",
        _matching_events(),
    )
    await ws_communicator.send_json_to(payload)
    await ws_communicator.wait()

    assert (await get_audit_rule_count()) == 1
    assert (await get_audit_action_count()) == 1
    assert (await get_audit_event_count()) == 2

    try:
        await ws_communicator.disconnect()
    except asyncio.CancelledError:
        pass


@pytest.mark.parametrize(
    "action_name", ["run_job_template", "run_workflow_template"]
)
@pytest.mark.django_db(transaction=True)
async def test_handle_actions(
    default_organization: models.Organization,
    action_name: str,
):
    rulebook_process_id = await _prepare_db_data(default_organization)
    job_instance = await _prepare_job_instance()

    ws_communicator = await create_ws_communicator_with_token(
        rulebook_process_id
    )
    connected, _ = await ws_communicator.connect()
    assert connected

    assert (await get_audit_rule_count()) == 0
    payload = create_action_payload(
        DUMMY_UUID,
        rulebook_process_id,
        job_instance.uuid,
        DUMMY_UUID,
        "2023-03-29T15:00:17.260803Z",
        _matching_events(),
        action_name=action_name,
    )
    await ws_communicator.send_json_to(payload)
    await ws_communicator.wait()

    assert (await get_audit_rule_count()) == 1
    assert (await get_audit_action_count()) == 1
    assert (await get_audit_event_count()) == 2

    event1, event2 = await get_audit_events()

    event1_data = payload["matching_events"]["m_1"]
    event2_data = payload["matching_events"]["m_0"]
    for event in [event1, event2]:
        if event1_data["meta"]["uuid"] == str(event.id):
            data = event1_data.copy()
        elif event2_data["meta"]["uuid"] == str(event.id):
            data = event2_data.copy()
        else:
            data = None

        assert data is not None
        meta = data.pop("meta")
        assert event.payload == data
        assert event.source_name == meta["source"]["name"]
        assert event.source_type == meta["source"]["type"]

    try:
        await ws_communicator.disconnect()
    except asyncio.CancelledError:
        pass


@pytest.mark.django_db(transaction=True)
async def test_rule_status_with_multiple_failed_actions(
    default_organization: models.Organization,
):
    rulebook_process_id = await _prepare_db_data(default_organization)
    job_instance = await _prepare_job_instance()

    ws_communicator = await create_ws_communicator_with_token(
        rulebook_process_id
    )
    connected, _ = await ws_communicator.connect()
    assert connected

    action1 = create_action_payload(
        DUMMY_UUID,
        rulebook_process_id,
        job_instance.uuid,
        DUMMY_UUID,
        "2023-03-29T15:00:17.260803Z",
        _matching_events(),
    )
    action2 = create_action_payload(
        DUMMY_UUID2,
        rulebook_process_id,
        job_instance.uuid,
        DUMMY_UUID,
        "2023-03-29T15:00:17.260803Z",
        _matching_events(),
        "failed",
    )
    await ws_communicator.send_json_to(action1)
    await ws_communicator.send_json_to(action2)
    await ws_communicator.wait()

    assert (await get_audit_action_count()) == 2
    assert (await get_audit_rule_count()) == 1

    rule = await get_first_audit_rule()
    assert rule.status == "failed"

    try:
        await ws_communicator.disconnect()
    except asyncio.CancelledError:
        pass


@pytest.mark.django_db(transaction=True)
async def test_handle_heartbeat(
    default_organization: models.Organization,
):
    rulebook_process_id = await _prepare_db_data(default_organization)
    rulebook_process = await get_rulebook_process(rulebook_process_id)

    ws_communicator = await create_ws_communicator_with_token(
        rulebook_process_id
    )
    connected, _ = await ws_communicator.connect()
    assert connected

    activation = await get_activation_by_rulebook_process(rulebook_process_id)
    assert activation.ruleset_stats == {}

    stats = [
        {
            "start": rulebook_process.started_at.strftime(DATETIME_FORMAT),
            "end": None,
            "numberOfRules": 1,
            "numberOfDisabledRules": 0,
            "rulesTriggered": 1,
            "eventsProcessed": 2000,
            "eventsMatched": 1,
            "eventsSuppressed": 1999,
            "permanentStorageSize": 0,
            "asyncResponses": 0,
            "bytesSentOnAsync": 0,
            "sessionId": 1,
            "ruleSetName": "ruleset1",
        },
        {
            "start": rulebook_process.started_at.strftime(DATETIME_FORMAT),
            "end": "2024-08-21T18:39:12.331Z",
            "numberOfRules": 10,
            "numberOfDisabledRules": 0,
            "rulesTriggered": 1,
            "eventsProcessed": 4000,
            "eventsMatched": 1,
            "eventsSuppressed": 3999,
            "permanentStorageSize": 0,
            "asyncResponses": 0,
            "bytesSentOnAsync": 0,
            "sessionId": 1,
            "ruleSetName": "ruleset2",
        },
    ]

    payloads = [
        {
            "type": "SessionStats",
            "activation_id": rulebook_process_id,
            "activation_instance_id": rulebook_process_id,
            "stats": stat,
            "reported_at": timezone.now().strftime(DATETIME_FORMAT),
        }
        for stat in stats
    ]

    for payload in payloads:
        await ws_communicator.send_json_to(payload)

    await ws_communicator.wait()

    updated_rulebook_process = await get_rulebook_process(rulebook_process_id)
    assert (
        updated_rulebook_process.updated_at.strftime(DATETIME_FORMAT)
    ) == payload["reported_at"]

    activation = await get_activation_by_rulebook_process(rulebook_process_id)
    assert activation.ruleset_stats is not None
    assert list(activation.ruleset_stats.keys()) == [
        stat["ruleSetName"] for stat in stats
    ]

    try:
        await ws_communicator.disconnect()
    except asyncio.CancelledError:
        pass


@pytest.mark.django_db(transaction=True)
async def test_handle_heartbeat_running_status(
    default_organization: models.Organization,
):
    rulebook_process_id = await _prepare_db_data(
        default_organization,
        ActivationStatus.STARTING,
    )
    rulebook_process = await get_rulebook_process(rulebook_process_id)

    ws_communicator = await create_ws_communicator_with_token(
        rulebook_process_id
    )
    connected, _ = await ws_communicator.connect()
    assert connected

    activation = await get_activation_by_rulebook_process(rulebook_process_id)
    assert activation.ruleset_stats == {}

    stats = [
        {
            "start": rulebook_process.started_at.strftime(DATETIME_FORMAT),
            "end": None,
            "numberOfRules": 1,
            "numberOfDisabledRules": 0,
            "rulesTriggered": 1,
            "eventsProcessed": 2000,
            "eventsMatched": 1,
            "eventsSuppressed": 1999,
            "permanentStorageSize": 0,
            "asyncResponses": 0,
            "bytesSentOnAsync": 0,
            "sessionId": 1,
            "ruleSetName": "ruleset1",
        },
    ]

    payloads = [
        {
            "type": "SessionStats",
            "activation_id": rulebook_process_id,
            "activation_instance_id": rulebook_process_id,
            "stats": stat,
            "reported_at": timezone.now().strftime(DATETIME_FORMAT),
        }
        for stat in stats
    ]

    for payload in payloads:
        await ws_communicator.send_json_to(payload)

    await ws_communicator.wait()

    activation = await monitor_activation(activation)
    assert activation.status == ActivationStatus.RUNNING

    try:
        await ws_communicator.disconnect()
    except asyncio.CancelledError:
        pass


@database_sync_to_async
def monitor_activation(activation: models.Activation):
    activation.latest_instance.activation_pod_id = "test"
    activation.latest_instance.save(update_fields=["activation_pod_id"])
    ActivationManager(activation, container_engine=mock.Mock()).monitor()
    activation.refresh_from_db()
    return activation


@pytest.mark.django_db(transaction=True)
async def test_multiple_rules_for_one_event(
    default_organization: models.Organization,
):
    rulebook_process_id = await _prepare_db_data(default_organization)
    job_instance = await _prepare_job_instance()

    ws_communicator = await create_ws_communicator_with_token(
        rulebook_process_id
    )
    connected, _ = await ws_communicator.connect()
    assert connected

    matching_events = _matching_events()

    action1 = create_action_payload(
        str(uuid.uuid4()),
        rulebook_process_id,
        job_instance.uuid,
        str(uuid.uuid4()),
        "2023-03-29T15:00:17.260803Z",
        matching_events,
    )
    action2 = create_action_payload(
        str(uuid.uuid4()),
        rulebook_process_id,
        job_instance.uuid,
        str(uuid.uuid4()),
        "2023-03-29T15:00:17.260803Z",
        matching_events,
    )

    await ws_communicator.send_json_to(action1)
    await ws_communicator.send_json_to(action2)
    await ws_communicator.wait()

    assert (await get_audit_action_count()) == 2
    assert (await get_audit_rule_count()) == 2
    assert (await get_audit_event_count()) == 2

    for event in await get_audit_events():
        assert await get_audit_event_action_count(event) == 2

    try:
        await ws_communicator.disconnect()
    except asyncio.CancelledError:
        pass


job_url_test_data = [
    (
        "run_job_template",
        "55",
        "http://gw/api/controller",
        "http://controller.com/jobs/1/",
        "http://gw/execution/jobs/playbook/55/details/",
    ),
    (
        "run_workflow_template",
        "55",
        "http://gw/api/controller",
        "http://controller.com/jobs/workflow/55/",
        "http://gw/execution/jobs/workflow/55/details/",
    ),
    (
        "run_job_template",
        "55",
        "http://gw/api/controller/",
        "http://controller.com/jobs/1/",
        "http://gw/execution/jobs/playbook/55/details/",
    ),
    (
        "run_workflow_template",
        "55",
        "http://gw/api/controller/",
        "http://controller.com/jobs/workflow/55/",
        "http://gw/execution/jobs/workflow/55/details/",
    ),
    (
        "run_job_template",
        "55",
        "http://controller.com",
        "http://controller.com/jobs/playbook/2/",
        "http://controller.com/#/jobs/playbook/55/details/",
    ),
    (
        "run_workflow_template",
        "55",
        "http://controller.com",
        "http://controller.com/jobs/workflow/2/",
        "http://controller.com/#/jobs/workflow/55/details/",
    ),
    (
        "run_job_template",
        "55",
        "http://controller.com/",
        "http://controller.com/jobs/playbook/2/",
        "http://controller.com/#/jobs/playbook/55/details/",
    ),
    (
        "run_workflow_template",
        "55",
        "http://controller.com/",
        "http://controller.com/jobs/workflow/2/",
        "http://controller.com/#/jobs/workflow/55/details/",
    ),
    (
        "run_workflow_template",
        "",
        "http://controller.com",
        "http://controller.com/jobs/workflow/2/",
        "http://controller.com/jobs/workflow/2/",
    ),
]


@pytest.mark.parametrize(
    "action_type, controller_job_id, api_url, old_url, new_url",
    job_url_test_data,
)
@pytest.mark.django_db(transaction=True)
async def test_controller_job_url(
    preseed_credential_types,
    action_type,
    controller_job_id,
    api_url,
    old_url,
    new_url,
    default_organization: models.Organization,
):
    my_aap_inputs = {
        "host": api_url,
        "username": "adam",
        "password": "secret",
        "ssl_verify": "no",
        "oauth_token": "",
    }
    rulebook_process_id = await _prepare_activation_with_controller_info(
        default_organization, my_aap_inputs
    )
    job_instance = await _prepare_job_instance()

    ws_communicator = await create_ws_communicator_with_token(
        rulebook_process_id
    )
    connected, _ = await ws_communicator.connect()
    assert connected

    assert (await get_audit_rule_count()) == 0
    payload = create_action_payload(
        DUMMY_UUID,
        rulebook_process_id,
        job_instance.uuid,
        DUMMY_UUID,
        "2023-03-29T15:00:17.260803Z",
        _matching_events(),
        "successful",
        action_type,
        old_url,
        controller_job_id,
    )
    await ws_communicator.send_json_to(payload)
    await ws_communicator.wait()

    assert (await get_audit_action_count()) == 1
    action = await get_audit_action_first()
    assert action.url == new_url

    try:
        await ws_communicator.disconnect()
    except asyncio.CancelledError:
        pass


@database_sync_to_async
def get_rulebook_process(instance_id):
    return models.RulebookProcess.objects.get(pk=instance_id)


@database_sync_to_async
def get_activation_by_rulebook_process(instance_id):
    return models.RulebookProcess.objects.get(pk=instance_id).get_parent()


@database_sync_to_async
def get_audit_events():
    return (
        models.AuditEvent.objects.first(),
        models.AuditEvent.objects.last(),
    )


@database_sync_to_async
def get_audit_events_first():
    return models.AuditEvent.objects.first()


@database_sync_to_async
def get_audit_action_first():
    return models.AuditAction.objects.first()


@database_sync_to_async
def get_audit_event_count():
    return models.AuditEvent.objects.count()


@database_sync_to_async
def get_audit_action_count():
    return models.AuditAction.objects.count()


@database_sync_to_async
def get_audit_event_action_count(event):
    return event.audit_actions.count()


@database_sync_to_async
def get_first_audit_rule():
    return models.AuditRule.objects.first()


@database_sync_to_async
def get_audit_rule_count():
    return models.AuditRule.objects.count()


@database_sync_to_async
def get_job_instance_count():
    return models.JobInstance.objects.count()


@database_sync_to_async
def get_activation_instance_job_instance_count():
    return models.ActivationInstanceJobInstance.objects.count()


@database_sync_to_async
def get_job_instance_event_count():
    return models.JobInstanceEvent.objects.count()


@database_sync_to_async
def remove_credential_type(cred_type: models.CredentialType):
    cred_type.delete()


@database_sync_to_async
def _prepare_activation_instance_with_credentials(
    default_organization: models.Organization,
    credentials: list[models.EdaCredential],
    system_vault_credential: models.EdaCredential = None,
):
    project, _ = models.Project.objects.get_or_create(
        name="test-project",
        url="https://github.com/test/project",
        git_hash="92156b2b76c6adb9afbd5688550a621bcc2e5782,",
        organization=default_organization,
    )

    rulebook, _ = models.Rulebook.objects.get_or_create(
        name="test-rulebook",
        rulesets=TEST_RULESETS,
        project=project,
        organization=default_organization,
    )

    decision_environment, _ = models.DecisionEnvironment.objects.get_or_create(
        name="de_test_name_1",
        organization=default_organization,
        defaults={
            "image_url": "de_test_image_url",
            "description": "de_test_description",
        },
    )

    user, _ = models.User.objects.get_or_create(
        username="luke.skywalker",
        defaults={
            "first_name": "Luke",
            "last_name": "Skywalker",
            "email": "luke.skywalker@example.com",
            "password": "secret",
        },
    )
    activation, _ = models.Activation.objects.get_or_create(
        name="test-activation",
        restart_policy=enums.RestartPolicy.ALWAYS,
        rulebook=rulebook,
        project=project,
        user=user,
        decision_environment=decision_environment,
        eda_system_vault_credential=system_vault_credential,
        organization=default_organization,
    )
    activation.eda_credentials.add(*credentials)

    rulebook_process, _ = models.RulebookProcess.objects.get_or_create(
        activation=activation,
        organization=default_organization,
        defaults={"name": f"rulebook {activation.name}-{uuid.uuid4()}"},
    )

    return rulebook_process.id


@database_sync_to_async
def _prepare_activation_with_controller_info(
    default_organization: models.Organization,
    inputs=AAP_INPUTS,
):
    project, _ = models.Project.objects.get_or_create(
        name="test-project",
        url="https://github.com/test/project",
        git_hash="92156b2b76c6adb9afbd5688550a621bcc2e5782,",
        organization=default_organization,
    )

    rulebook, _ = models.Rulebook.objects.get_or_create(
        name="test-rulebook",
        rulesets=TEST_RULESETS,
        project=project,
        organization=default_organization,
    )

    decision_environment, _ = models.DecisionEnvironment.objects.get_or_create(
        name="de_test_name_1",
        organization=default_organization,
        defaults={
            "image_url": "de_test_image_url",
            "description": "de_test_description",
        },
    )

    user, _ = models.User.objects.get_or_create(
        username="luke.skywalker",
        defaults={
            "first_name": "Luke",
            "last_name": "Skywalker",
            "email": "luke.skywalker@example.com",
            "password": "secret",
        },
    )
    aap_credential_type = models.CredentialType.objects.get(
        name=enums.DefaultCredentialType.AAP
    )

    credential, _ = models.EdaCredential.objects.get_or_create(
        name="eda_credential",
        credential_type=aap_credential_type,
        organization=default_organization,
        defaults={
            "inputs": inputs,
            "managed": False,
        },
    )

    system_credential = _prepare_system_vault_credential(default_organization)

    activation, _ = models.Activation.objects.get_or_create(
        name="test-activation",
        restart_policy=enums.RestartPolicy.ALWAYS,
        rulebook=rulebook,
        project=project,
        user=user,
        decision_environment=decision_environment,
        organization=default_organization,
        eda_system_vault_credential=system_credential,
    )
    activation.eda_credentials.add(credential)

    rulebook_process, _ = models.RulebookProcess.objects.get_or_create(
        activation=activation,
        organization=default_organization,
        defaults={"name": f"rulebook {activation.name}-{uuid.uuid4()}"},
    )

    return rulebook_process.id


@database_sync_to_async
def _prepare_db_data(
    default_organization: models.Organization, status=ActivationStatus.RUNNING
):
    project, _ = models.Project.objects.get_or_create(
        name="test-project",
        url="https://github.com/test/project",
        git_hash="92156b2b76c6adb9afbd5688550a621bcc2e5782,",
        organization=default_organization,
    )

    rulebook, _ = models.Rulebook.objects.get_or_create(
        name="test-rulebook",
        rulesets=TEST_RULESETS,
        project=project,
        organization=default_organization,
    )

    user, _ = models.User.objects.get_or_create(
        username="luke.skywalker",
        defaults={
            "first_name": "Luke",
            "last_name": "Skywalker",
            "email": "luke.skywalker@example.com",
            "password": "secret",
        },
    )

    token = models.AwxToken.objects.get_or_create(
        user=user, name="token", token="XXX"
    )
    decision_environment, _ = models.DecisionEnvironment.objects.get_or_create(
        name="de_test_name_1",
        organization=default_organization,
        defaults={
            "image_url": "de_test_image_url",
            "description": "de_test_description",
        },
    )

    activation, _ = models.Activation.objects.get_or_create(
        name="test-activation",
        restart_policy=enums.RestartPolicy.ALWAYS,
        extra_var=TEST_EXTRA_VAR,
        rulebook=rulebook,
        project=project,
        user=user,
        decision_environment=decision_environment,
        awx_token=token[0],
        status=status,
        organization=default_organization,
    )

    rulebook_process, _ = models.RulebookProcess.objects.get_or_create(
        defaults={"name": f"rulebook {activation.name}-{uuid.uuid4()}"},
        activation=activation,
        status=status,
        organization=default_organization,
    )

    return rulebook_process.id


@database_sync_to_async
def _prepare_activation_instance_without_extra_var(
    default_organization: models.Organization,
):
    project = models.Project.objects.create(
        name="test-project-no-extra_var",
        url="https://github.com/test/project",
        git_hash="92156b2b76c6adb9afbd5688550a621bcc2e5782,",
        organization=default_organization,
    )

    rulebook = models.Rulebook.objects.create(
        name="test-rulebook",
        rulesets=TEST_RULESETS,
        project=project,
        organization=default_organization,
    )

    user, _ = models.User.objects.get_or_create(
        username="luke.skywalker2",
        defaults={
            "first_name": "Luke",
            "last_name": "Skywalker2",
            "email": "luke.skywalker2@example.com",
            "password": "secret",
        },
    )

    token = models.AwxToken.objects.get_or_create(
        user=user, name="token", token="XXX"
    )
    decision_environment, _ = models.DecisionEnvironment.objects.get_or_create(
        name="de_test_name_2",
        organization=default_organization,
        defaults={
            "image_url": "de_test_image_url",
            "description": "de_test_description",
        },
    )

    activation = models.Activation.objects.create(
        name="test-activation-no-extra_var",
        restart_policy=enums.RestartPolicy.ALWAYS,
        rulebook=rulebook,
        project=project,
        user=user,
        decision_environment=decision_environment,
        awx_token=token[0],
        organization=default_organization,
    )

    rulebook_process = models.RulebookProcess.objects.create(
        name=f"rulebook {activation.name}-{uuid.uuid4()}",
        activation=activation,
        organization=default_organization,
    )

    return rulebook_process.id


@database_sync_to_async
def _prepare_activation_instance_no_token(
    default_organization: models.Organization,
):
    project = models.Project.objects.create(
        name="test-project-no-token",
        url="https://github.com/test/project",
        git_hash="92156b2b76c6adb9afbd5688550a621bcc2e5782,",
        organization=default_organization,
    )

    rulebook = models.Rulebook.objects.create(
        name="test-rulebook",
        rulesets=TEST_RULESETS,
        project=project,
        organization=default_organization,
    )

    user, _ = models.User.objects.get_or_create(
        username="obiwan.kenobi",
        defaults={
            "first_name": "ObiWan",
            "last_name": "Kenobi",
            "email": "obiwan@jedicouncil.com",
            "password": "secret",
        },
    )

    decision_environment, _ = models.DecisionEnvironment.objects.get_or_create(
        name="de_no_token",
        organization=default_organization,
        defaults={
            "image_url": "de_test_image_url",
            "description": "de_test_description",
        },
    )

    activation = models.Activation.objects.create(
        name="test-activation-no-token",
        restart_policy=enums.RestartPolicy.ALWAYS,
        rulebook=rulebook,
        project=project,
        user=user,
        decision_environment=decision_environment,
        organization=default_organization,
    )

    rulebook_process = models.RulebookProcess.objects.create(
        name=f"rulebook {activation.name}-{uuid.uuid4()}",
        activation=activation,
        organization=default_organization,
    )

    return rulebook_process.id


@database_sync_to_async
def _prepare_job_instance():
    job_instance, _ = models.JobInstance.objects.get_or_create(
        uuid="940730a1-8b6f-45f3-84c9-bde8f04390e0",
        action="debug",
        name="test",
        ruleset="test-ruleset",
        rule="test-rule",
        hosts="test-hosts",
    )
    return job_instance


@database_sync_to_async
def _create_activation_job_association(
    activation_instance_id: int, job_instance_id: int
):
    """Create association between activation instance and job instance.

    Required for ANSIBLE_EVENT security validation which resolves
    activation from job_id.
    """
    models.ActivationInstanceJobInstance.objects.get_or_create(
        activation_instance_id=activation_instance_id,
        job_instance_id=job_instance_id,
    )


@database_sync_to_async
def _create_jwt_token_sync(activation_id=None):
    """Sync wrapper for creating JWT tokens."""
    return create_jwt_token(activation_instance_id=activation_id)


async def create_ws_communicator_with_token(activation_id=None):
    """Helper to create a WebSocket communicator with proper JWT
    authentication.

    Args:
        activation_id: Optional activation instance ID to scope the token
        to. If None, creates a token without scope.
    """
    # Create a JWT token scoped to the activation instance
    access_token, _ = await _create_jwt_token_sync(activation_id)

    return WebsocketCommunicator(
        AnsibleRulebookConsumer.as_asgi(),
        "ws/",
        headers=[(b"authorization", f"Bearer {access_token}".encode())],
    )


@pytest_asyncio.fixture(scope="function")
async def ws_communicator() -> Generator[WebsocketCommunicator, None, None]:
    # Create a communicator without token for backwards compatibility
    # Individual tests should use create_ws_communicator_with_token()
    # if they need tokens
    communicator = await create_ws_communicator_with_token()
    connected, _ = await communicator.connect()
    assert connected

    yield communicator

    # Handle CancelledError gracefully during fixture teardown
    # This can occur in Django 5.x when the async task has already been
    # cancelled before disconnect() is called
    try:
        await communicator.disconnect()
    except asyncio.CancelledError:
        # Task was already cancelled, nothing more to do
        pass


def create_action_payload(
    action_uuid,
    activation_instance_id,
    job_instance_uuid,
    rule_uuid,
    rule_run_at,
    matching_events,
    action_status="successful",
    action_name="run_playbook",
    action_url="https://www.example.com/",
    controller_job_id=55,
):
    return {
        "type": "Action",
        "action": action_name,
        "action_uuid": action_uuid,
        "activation_id": activation_instance_id,
        "activation_instance_id": activation_instance_id,
        "job_id": job_instance_uuid,
        "ruleset": "ruleset",
        "rule": "rule",
        "ruleset_uuid": DUMMY_UUID,
        "rule_uuid": rule_uuid,
        "run_at": "2023-03-29T15:00:17.260803Z",
        "rule_run_at": rule_run_at,
        "matching_events": matching_events,
        "status": action_status,
        "message": "Action run successfully",
        "url": action_url,
        "controller_job_id": controller_job_id,
    }


def _matching_events():
    return {
        "m_1": _create_event(7, str(uuid.uuid4())),
        "m_0": _create_event(3, str(uuid.uuid4())),
    }


def _create_event(data, uuid):
    return {
        "meta": {
            "received_at": "2023-03-29T15:00:17.260803Z",
            "source": {
                "name": "my test source",
                "type": "ansible.eda.range",
            },
            "uuid": uuid,
        },
        "i": data,
    }


@pytest.mark.parametrize(
    (
        "credential_type_inputs",
        "credential_type_injectors",
        "credential_inputs",
        "file_contents",
    ),
    [
        (
            {
                "fields": [
                    {"id": "cert", "label": "Certificate", "type": "string"},
                    {"id": "key", "label": "Key", "type": "string"},
                    {"id": "optional", "label": "Optional", "type": "string"},
                ]
            },
            {
                "file": {
                    "template.cert_file": "[mycert]\n{{ cert }}",
                    "template.empty": "",
                    "template.optional": "{{ optional }}",
                },
            },
            {
                "cert": "This is a certificate",
                "key": "This is a key",
                "optional": "",
            },
            [
                {
                    "data": base64.b64encode(
                        "[mycert]\nThis is a certificate".encode()
                    ).decode(),
                    "template_key": "template.cert_file",
                },
            ],
        ),
        (
            {
                "fields": [
                    {"id": "fdata", "label": "File Data", "type": "string"},
                ]
            },
            {
                "file": {
                    "template.myfile": "{{ fdata }}",
                },
            },
            {"fdata": "{'x':[{'name': 'Fred'}]}"},
            [
                {
                    "data": base64.b64encode(
                        "{'x': [{'name': 'Fred'}]}".encode()
                    ).decode(),
                    "template_key": "template.myfile",
                },
            ],
        ),
        (
            {},
            {
                "file": {
                    "template.other_file": "abc",
                },
            },
            {},
            [
                {
                    "data": base64.b64encode("abc".encode()).decode(),
                    "template_key": "template.other_file",
                },
            ],
        ),
        (
            {
                "fields": [
                    {
                        "id": "keytab",
                        "label": "KeyTab",
                        "format": "binary_base64",
                        "secret": True,
                    },
                ]
            },
            {
                "file": {
                    "template.keytab_file": "{{ keytab }}",
                },
            },
            {
                "keytab": base64.b64encode(bytes([1, 2, 3, 4, 5])).decode(),
            },
            [
                {
                    "data": base64.b64encode(bytes([1, 2, 3, 4, 5])).decode(),
                    "template_key": "template.keytab_file",
                    "data_format": "binary",
                },
            ],
        ),
    ],
)
@pytest.mark.django_db(transaction=True)
async def test_handle_workers_with_file_contents(
    preseed_credential_types,
    default_organization: models.Organization,
    credential_type_inputs: dict[str, any],
    credential_type_injectors: dict[str, any],
    credential_inputs: dict[str, any],
    file_contents: list[dict[str, any]],
):
    eda_credential = await _prepare_credential(
        credential_type_inputs,
        credential_type_injectors,
        credential_inputs,
        default_organization,
    )

    rulebook_process_id = await _prepare_activation_instance_with_credentials(
        default_organization,
        [eda_credential],
    )

    ws_communicator = await create_ws_communicator_with_token(
        rulebook_process_id
    )
    connected, _ = await ws_communicator.connect()
    assert connected

    payload = {
        "type": "Worker",
        "activation_id": rulebook_process_id,
        "activation_instance_id": rulebook_process_id,
    }
    await ws_communicator.send_json_to(payload)
    check_data = [("Rulebook", None)]
    for fc in file_contents:
        check_data.append(("FileContents", fc))
    check_data.append(("EndOfResponse", None))

    for type, data in check_data:
        response = await ws_communicator.receive_json_from(timeout=TIMEOUT)
        assert response["type"] == type
        if data:
            for key, value in data.items():
                assert response[key] == value

    await ws_communicator.disconnect()


@pytest.mark.django_db(transaction=True)
async def test_handle_workers_with_env_vars(
    preseed_credential_types,
    default_organization: models.Organization,
):
    eda_credential = await _prepare_aap_credential_async(default_organization)
    system_credential = await _prepare_system_vault_credential_async(
        default_organization
    )
    rulebook_process_id = await _prepare_activation_instance_with_credentials(
        default_organization,
        [eda_credential],
        system_credential,
    )

    ws_communicator = await create_ws_communicator_with_token(
        rulebook_process_id
    )
    connected, _ = await ws_communicator.connect()
    assert connected

    payload = {
        "type": "Worker",
        "activation_id": rulebook_process_id,
        "activation_instance_id": rulebook_process_id,
    }
    await ws_communicator.send_json_to(payload)

    for type in [
        "Rulebook",
        "ControllerInfo",
        "VaultCollection",
        "EnvVars",
        "EndOfResponse",
    ]:
        response = await ws_communicator.receive_json_from(timeout=TIMEOUT)
        assert response["type"] == type
        if type == "EnvVars":
            assert response["data"].startswith("QUFQX0hPU1ROQU1FOiBodHRwczovL")

    await ws_communicator.disconnect()


@pytest.mark.django_db(transaction=True)
async def test_receive_object_not_exist(
    ws_communicator: WebsocketCommunicator,
    default_organization: models.Organization,
):
    # Use invalid activation_id to trigger ObjectDoesNotExist
    payload = {
        "type": "Job",
        "job_id": "940730a1-8b6f-45f3-84c9-bde8f04390e0",
        "ansible_rulebook_id": 100000000,
        "name": "ansible.eda.hello",
        "ruleset": "ruleset",
        "rule": "rule",
        "hosts": "hosts",
        "action": "run_playbook",
    }
    await ws_communicator.send_json_to(payload)
    await ws_communicator.wait()


@pytest.mark.django_db(transaction=True)
async def test_insert_audit_rule_invalid_activation(
    default_organization: models.Organization,
    eda_caplog,
):
    await _prepare_db_data(default_organization)

    # Test with invalid activation ID
    invalid_activation_id = 100000000
    job_uuid = "940730a1-8b6f-45f3-84c9-bde8f04390e0"

    # Create communicator with token scoped to invalid activation ID
    # This allows token validation to pass and reach the code that checks
    # if the RulebookProcess exists
    ws_communicator = await create_ws_communicator_with_token(
        invalid_activation_id
    )
    connected, _ = await ws_communicator.connect()
    assert connected

    payload = create_action_payload(
        str(uuid.uuid4()),
        invalid_activation_id,
        job_uuid,
        str(uuid.uuid4()),
        datetime.now().isoformat(),
        _matching_events(),
    )

    initial_audit_count = await get_audit_rule_count()

    with patch(
        "aap_eda.wsapi.consumers.AnsibleRulebookConsumer._set_log_tracking_id"
    ):
        await ws_communicator.send_json_to(payload)
        await ws_communicator.wait()

        # Verify no audit records created and error is logged
        assert await get_audit_rule_count() == initial_audit_count
        assert "RulebookProcess 100000000 not found" in eda_caplog.text

    try:
        await ws_communicator.disconnect()
    except asyncio.CancelledError:
        pass


@pytest.mark.django_db(transaction=True)
async def test_get_activation_with_exception(
    ws_communicator: WebsocketCommunicator,
    eda_caplog,
):
    consumer = AnsibleRulebookConsumer()

    invalid_uuid = "100000000"
    with pytest.raises(ObjectDoesNotExist):
        await consumer.get_activation(invalid_uuid)

    assert "RulebookProcess 100000000 not found" in eda_caplog.text


@pytest.mark.django_db(transaction=True)
async def test_get_controller_info_from_aap_cred(
    ws_communicator: WebsocketCommunicator,
    default_organization: models.Organization,
    preseed_credential_types,
    caplog_factory,
):
    eda_caplog = caplog_factory(logger, logging.DEBUG)
    eda_credential = await _prepare_aap_credential_async(default_organization)
    rulebook_process_id = await _prepare_activation_instance_with_credentials(
        default_organization,
        [eda_credential],
    )
    activation = await get_activation_by_rulebook_process(rulebook_process_id)

    consumer = AnsibleRulebookConsumer()
    result = await consumer.get_controller_info_from_aap_cred(activation)
    assert result.url == "https://controller_url/"
    assert result.username == "adam"

    await remove_credential_type(eda_credential.credential_type)
    result = await consumer.get_controller_info_from_aap_cred(activation)
    assert result is None
    assert '"AAP" credential type not found' in eda_caplog.text


@database_sync_to_async
def _prepare_credential(
    credential_type_inputs: dict,
    credential_type_injectors: dict,
    credential_inputs: dict,
    default_organization: models.Organization,
) -> models.EdaCredential:
    credential_type = models.CredentialType.objects.create(
        name="sample_credential_type",
        inputs=credential_type_inputs,
        injectors=credential_type_injectors,
    )

    return models.EdaCredential.objects.create(
        name="sample_eda_credential",
        inputs=credential_inputs,
        managed=False,
        credential_type=credential_type,
        organization=default_organization,
    )


@database_sync_to_async
def _prepare_aap_credential_async(
    organization: models.Organization,
):
    return _prepare_aap_credential(organization)


def _prepare_aap_credential(
    organization: models.Organization,
) -> models.EdaCredential:
    aap_credential_type = models.CredentialType.objects.get(
        name=enums.DefaultCredentialType.AAP
    )

    data = "secret"
    return models.EdaCredential.objects.create(
        name="eda_aap_credential",
        inputs={
            "host": "https://controller_url/",
            "username": "adam",
            "password": data,
        },
        credential_type=aap_credential_type,
        organization=organization,
    )


@database_sync_to_async
def _prepare_system_vault_credential_async(
    organization: models.Organization,
) -> models.EdaCredential:
    return _prepare_system_vault_credential(organization)


def _prepare_system_vault_credential(
    organization: models.Organization,
) -> models.EdaCredential:
    vault_credential_type = models.CredentialType.objects.get(
        name=enums.DefaultCredentialType.VAULT
    )

    return models.EdaCredential.objects.create(
        name="eda_system_credential",
        inputs={"vault_id": "adam", "vault_password": "secret"},
        managed=False,
        credential_type=vault_credential_type,
        organization=organization,
    )


# Tests for Rule Engine Credential handling in WebSocket Consumer


@database_sync_to_async
def _prepare_rule_engine_credential(
    organization: models.Organization,
    name: str = "test-rule-engine-credential",
) -> models.EdaCredential:
    """Helper to create a rule engine credential for testing."""
    from aap_eda.core.utils.credentials import inputs_to_store

    rule_engine_cred_type = models.CredentialType.objects.get(
        name=enums.DefaultCredentialType.EDA_RULE_ENGINE
    )

    return models.EdaCredential.objects.create(
        name=name,
        credential_type=rule_engine_cred_type,
        inputs=inputs_to_store(
            {
                "postgres_db_host": "localhost",
                "postgres_db_port": "5432",
                "postgres_db_name": "testdb",
                "postgres_db_user": "testuser",
                "postgres_db_password": "testpass",
                "postgres_sslmode": "prefer",
                "postgres_sslcert": "",
                "postgres_sslkey": "",
                "postgres_sslrootcert": "",
                "postgres_sslpassword": "",
                "primary_encryption_secret": "secret123",
            }
        ),
        organization=organization,
    )


@database_sync_to_async
def _prepare_activation_with_rule_engine_credential(
    default_organization: models.Organization,
    rule_engine_credential: models.EdaCredential,
) -> int:
    """Create activation with persistence and rule engine credential."""
    project, _ = models.Project.objects.get_or_create(
        name="test-project-persistence",
        url="https://github.com/test/project",
        git_hash="persistence123",
        organization=default_organization,
    )

    rulebook, _ = models.Rulebook.objects.get_or_create(
        name="test-rulebook-persistence",
        rulesets=TEST_RULESETS,
        project=project,
        organization=default_organization,
    )

    user, _ = models.User.objects.get_or_create(
        username="test.persistence",
        defaults={
            "first_name": "Test",
            "last_name": "Persistence",
            "email": "test.persistence@example.com",
            "password": "secret",
        },
    )

    decision_environment, _ = models.DecisionEnvironment.objects.get_or_create(
        name="de_persistence",
        organization=default_organization,
        defaults={
            "image_url": "de_test_image",
            "description": "de for persistence",
        },
    )

    activation, _ = models.Activation.objects.get_or_create(
        name="test-activation-persistence",
        restart_policy=enums.RestartPolicy.ALWAYS,
        extra_var=TEST_EXTRA_VAR,
        rulebook=rulebook,
        project=project,
        user=user,
        decision_environment=decision_environment,
        status=ActivationStatus.RUNNING,
        organization=default_organization,
        enable_persistence=True,
        rule_engine_credential=rule_engine_credential,
    )

    rulebook_process, _ = models.RulebookProcess.objects.get_or_create(
        defaults={"name": f"rulebook {activation.name}-{uuid.uuid4()}"},
        activation=activation,
        status=ActivationStatus.RUNNING,
        organization=default_organization,
    )

    return rulebook_process.id


@pytest.mark.django_db(transaction=True)
async def test_get_rule_engine_credential_with_user_provided(
    default_organization: models.Organization,
    preseed_credential_types,
):
    """Test activation with user-provided rule engine credential works."""
    # Create a rule engine credential
    rule_engine_cred = await _prepare_rule_engine_credential(
        default_organization
    )

    # Create activation with persistence and rule engine credential
    process_id = await _prepare_activation_with_rule_engine_credential(
        default_organization, rule_engine_cred
    )

    ws_communicator = await create_ws_communicator_with_token(process_id)
    connected, _ = await ws_communicator.connect()
    assert connected

    # Send Worker payload - should work without errors
    payload = {
        "type": "Worker",
        "activation_id": process_id,
        "activation_instance_id": process_id,
    }
    await ws_communicator.send_json_to(payload)

    # Just verify we get EndOfResponse without errors
    received_end = False
    for _ in range(10):  # Allow more messages
        try:
            response = await ws_communicator.receive_json_from(timeout=TIMEOUT)
            if response["type"] == "EndOfResponse":
                received_end = True
                break
        except asyncio.TimeoutError:
            break

    assert received_end, "Should receive EndOfResponse"

    await ws_communicator.disconnect()


@pytest.mark.django_db(transaction=True)
async def test_get_rule_engine_credential_persistence_disabled(
    default_organization: models.Organization,
    preseed_credential_types,
):
    """Test activation without persistence works normally."""
    # Create activation WITHOUT persistence
    process_id = await _prepare_db_data(default_organization)

    ws_communicator = await create_ws_communicator_with_token(process_id)
    connected, _ = await ws_communicator.connect()
    assert connected

    # Send Worker payload
    payload = {
        "type": "Worker",
        "activation_id": process_id,
        "activation_instance_id": process_id,
    }
    await ws_communicator.send_json_to(payload)

    # Expect standard message sequence (no persistence-related messages)
    for message_type in [
        "ExtraVars",
        "Rulebook",
        "ControllerInfo",
        "EndOfResponse",
    ]:
        response = await ws_communicator.receive_json_from(timeout=TIMEOUT)
        assert response["type"] == message_type

    await ws_communicator.disconnect()


@database_sync_to_async
def _get_existing_default_rule_engine_credential() -> models.EdaCredential:
    """Check if default system rule engine credential exists."""
    from aap_eda.settings import core as settings

    return models.EdaCredential.objects.filter(
        name=settings.DEFAULT_SYSTEM_RULE_ENGINE_CREDENTIAL_NAME
    ).first()


@database_sync_to_async
def _prepare_default_rule_engine_credential(
    organization: models.Organization,
) -> models.EdaCredential:
    """Helper to create default system rule engine credential."""
    from aap_eda.core.utils.credentials import inputs_to_store
    from aap_eda.settings import core as settings

    rule_engine_cred_type = models.CredentialType.objects.get(
        name=enums.DefaultCredentialType.EDA_RULE_ENGINE
    )

    return models.EdaCredential.objects.create(
        name=settings.DEFAULT_SYSTEM_RULE_ENGINE_CREDENTIAL_NAME,
        credential_type=rule_engine_cred_type,
        inputs=inputs_to_store(
            {
                "postgres_db_host": "default-host",
                "postgres_db_port": "5432",
                "postgres_db_name": "defaultdb",
                "postgres_db_user": "defaultuser",
                "postgres_db_password": "defaultpass",
                "postgres_sslmode": "prefer",
                "postgres_sslcert": "",
                "postgres_sslkey": "",
                "postgres_sslrootcert": "",
                "postgres_sslpassword": "",
                "primary_encryption_secret": "defaultsecret",
            }
        ),
        organization=organization,
        managed=True,
    )


@database_sync_to_async
def _prepare_activation_with_default_rule_engine_credential(
    default_organization: models.Organization,
) -> int:
    """Create activation with persistence but no explicit credential."""
    project, _ = models.Project.objects.get_or_create(
        name="test-project-default-persistence",
        url="https://github.com/test/project",
        git_hash="defaultpersistence123",
        organization=default_organization,
    )

    rulebook, _ = models.Rulebook.objects.get_or_create(
        name="test-rulebook-default-persistence",
        rulesets=TEST_RULESETS,
        project=project,
        organization=default_organization,
    )

    user, _ = models.User.objects.get_or_create(
        username="test.default.persistence",
        defaults={
            "first_name": "Test",
            "last_name": "DefaultPersistence",
            "email": "test.default.persistence@example.com",
            "password": "secret",
        },
    )

    decision_environment, _ = models.DecisionEnvironment.objects.get_or_create(
        name="de_default_persistence",
        organization=default_organization,
        defaults={
            "image_url": "de_default_test_image",
            "description": "de for default persistence",
        },
    )

    activation, _ = models.Activation.objects.get_or_create(
        name="test-activation-default-persistence",
        restart_policy=enums.RestartPolicy.ALWAYS,
        extra_var=TEST_EXTRA_VAR,
        rulebook=rulebook,
        project=project,
        user=user,
        decision_environment=decision_environment,
        status=ActivationStatus.RUNNING,
        organization=default_organization,
        enable_persistence=True,
        rule_engine_credential=None,  # No explicit credential
    )

    rulebook_process, _ = models.RulebookProcess.objects.get_or_create(
        defaults={"name": f"rulebook {activation.name}-{uuid.uuid4()}"},
        activation=activation,
        status=ActivationStatus.RUNNING,
        organization=default_organization,
    )

    return rulebook_process.id


@pytest.mark.django_db(transaction=True)
async def test_get_rule_engine_credential_uses_default(
    default_organization: models.Organization,
    preseed_credential_types,
):
    """Test activation uses default rule engine credential."""
    # Check if default credential exists, create one if not for testing
    existing_default = await _get_existing_default_rule_engine_credential()
    if not existing_default:
        await _prepare_default_rule_engine_credential(default_organization)

    # Create activation with persistence but no explicit credential
    process_id = await _prepare_activation_with_default_rule_engine_credential(
        default_organization
    )

    ws_communicator = await create_ws_communicator_with_token(process_id)
    connected, _ = await ws_communicator.connect()
    assert connected

    # Send Worker payload - should use default credential
    payload = {
        "type": "Worker",
        "activation_id": process_id,
        "activation_instance_id": process_id,
    }
    await ws_communicator.send_json_to(payload)

    # Verify we get EndOfResponse
    received_end = False
    for _ in range(10):
        try:
            response = await ws_communicator.receive_json_from(timeout=TIMEOUT)
            if response["type"] == "EndOfResponse":
                received_end = True
                break
        except asyncio.TimeoutError:
            break

    assert received_end, "Should receive EndOfResponse with default credential"

    await ws_communicator.disconnect()
