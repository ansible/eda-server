#  Copyright 2024 Red Hat, Inc.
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

import logging

import pytest
from django.core.exceptions import ImproperlyConfigured
from dynaconf import Dynaconf

from aap_eda.core.enums import RulebookProcessLogLevel
from aap_eda.settings import core, defaults
from aap_eda.settings.post_load import (
    RESOURCE_SYNC_TASK,
    apply_resource_sync_interval,
    get_boolean,
    get_rulebook_process_log_level,
    post_loading,
)


@pytest.fixture
def mock_settings():
    mock_settings = Dynaconf(settings_files=[defaults.__file__, core.__file__])
    mock_settings.SECRET_KEY = "secret"
    return mock_settings


@pytest.mark.parametrize(
    "value,expected",
    [
        ("debug", RulebookProcessLogLevel.DEBUG),
        ("info", RulebookProcessLogLevel.INFO),
        ("error", RulebookProcessLogLevel.ERROR),
        ("-v", RulebookProcessLogLevel.INFO),
        ("-vv", RulebookProcessLogLevel.DEBUG),
        (None, RulebookProcessLogLevel.ERROR),
    ],
)
def test_rulebook_log_level(mock_settings, value, expected):
    mock_settings.ANSIBLE_RULEBOOK_LOG_LEVEL = value

    result = get_rulebook_process_log_level(mock_settings)

    assert result == expected


def test_rulebook_log_level_invalid(mock_settings):
    mock_settings.ANSIBLE_RULEBOOK_LOG_LEVEL = "invalid"
    with pytest.raises(ImproperlyConfigured):
        get_rulebook_process_log_level(mock_settings)


@pytest.mark.parametrize(
    "value,expected",
    [
        ("true", True),
        ("True", True),
        ("False", False),
        ("false", False),
        ("yes", True),
        ("no", False),
        ("1", True),
        ("0", False),
        ("", False),
        ("anything", False),
    ],
)
def test_get_boolean(mock_settings, value, expected):
    mock_settings.DEBUG = value
    result = get_boolean(mock_settings, "DEBUG")
    assert result == expected


def test_get_boolean_exception(mock_settings):
    mock_settings.DEBUG = ["something", "else"]
    with pytest.raises(ImproperlyConfigured):
        get_boolean(mock_settings, "DEBUG")


@pytest.mark.parametrize("interval,expected", [(None, 900), (1800, 1800)])
def test_resource_server_sync(mock_settings, interval, expected):
    mock_settings.RESOURCE_SERVER = {
        "SECRET_KEY": "secret",
        "URL": "https://localhost",
        "VALIDATE_HTTPS": False,
    }
    if interval is not None:
        mock_settings.RESOURCE_SYNC_INTERVAL_SECONDS = interval
    post_loading(mock_settings)
    assert RESOURCE_SYNC_TASK in mock_settings.DISPATCHERD_SCHEDULE_TASKS
    assert (
        mock_settings.DISPATCHERD_SCHEDULE_TASKS[RESOURCE_SYNC_TASK][
            "schedule"
        ]
        == expected
    )


def test_apply_resource_sync_interval_after_dab_default(mock_settings):
    """DAB defaults load after post_loading; refresh picks them up."""
    mock_settings.RESOURCE_SERVER = {
        "SECRET_KEY": "secret",
        "URL": "https://localhost",
        "VALIDATE_HTTPS": False,
    }
    post_loading(mock_settings)
    # Simulate dynaconf copying the schedule into worker settings.
    mock_settings.DISPATCHERD_DEFAULT_WORKER_SETTINGS = {
        "producers": {
            "ScheduledProducer": {
                "task_schedule": {
                    RESOURCE_SYNC_TASK: {"schedule": 900},
                }
            }
        }
    }
    mock_settings.RESOURCE_SYNC_INTERVAL_SECONDS = 30
    apply_resource_sync_interval(mock_settings)
    assert (
        mock_settings.DISPATCHERD_SCHEDULE_TASKS[RESOURCE_SYNC_TASK][
            "schedule"
        ]
        == 30
    )
    worker_schedule = mock_settings.DISPATCHERD_DEFAULT_WORKER_SETTINGS[
        "producers"
    ]["ScheduledProducer"]["task_schedule"]
    assert worker_schedule[RESOURCE_SYNC_TASK]["schedule"] == 30


def test_apply_resource_sync_interval_noop_without_task(mock_settings):
    apply_resource_sync_interval(mock_settings)
    assert RESOURCE_SYNC_TASK not in mock_settings.DISPATCHERD_SCHEDULE_TASKS


def test_duplicated_worker_queue(mock_settings):
    mock_settings.RULEBOOK_WORKER_QUEUES = ["activation", "activation"]
    with pytest.raises(ImproperlyConfigured):
        post_loading(mock_settings)


def test_rulebook_queue_name_exists_in_worker_queues(mock_settings):
    """Explicitly set queue name not in worker queues should fail."""
    mock_settings.RULEBOOK_WORKER_QUEUES = [
        "activation-node1",
        "activation-node2",
    ]
    mock_settings.RULEBOOK_QUEUE_NAME = "some-other-name"
    with pytest.raises(ImproperlyConfigured):
        post_loading(mock_settings)


def test_default_queue_name_skips_validation_in_multinode(mock_settings):
    """Non-worker services keep the default queue name in multinode."""
    mock_settings.RULEBOOK_WORKER_QUEUES = [
        "activation-node1",
        "activation-node2",
    ]
    mock_settings.RULEBOOK_QUEUE_NAME = "activation"
    post_loading(mock_settings)


def test_matching_queue_name_passes_validation(mock_settings):
    """Activation worker with queue name in worker queues should pass."""
    mock_settings.RULEBOOK_WORKER_QUEUES = [
        "activation-node1",
        "activation-node2",
    ]
    mock_settings.RULEBOOK_QUEUE_NAME = "activation-node1"
    post_loading(mock_settings)


@pytest.mark.parametrize(
    ("name", "value", "expected"),
    [
        (
            "EVENT_STREAM_BASE_URL",
            "https://myhost.com/esbu",
            "https://myhost.com/esbu/",
        ),
        (
            "EVENT_STREAM_BASE_URL",
            "https://myhost.com/esbu/",
            "https://myhost.com/esbu/",
        ),
        ("EVENT_STREAM_BASE_URL", None, None),
        ("EVENT_STREAM_BASE_URL", 20, ImproperlyConfigured),
        ("SESSION_COOKIE_AGE", "20", 20),
        ("SESSION_COOKIE_AGE", 20, 20),
        ("SESSION_COOKIE_AGE", "not number", ImproperlyConfigured),
        ("RULEBOOK_QUEUE_NAME", " activation ", "activation"),
        ("RULEBOOK_QUEUE_NAME", ["name"], ImproperlyConfigured),
        ("RULEBOOK_QUEUE_NAME", 20, ImproperlyConfigured),
        ("ALLOWED_HOSTS", "h1,h2", ["h1", "h2"]),
        ("ALLOWED_HOSTS", ["h1", "h2"], ["h1", "h2"]),
        ("ALLOWED_HOSTS", 20, ImproperlyConfigured),
        ("PODMAN_EXTRA_ARGS", {"opt": "val"}, {"opt": "val"}),
        ("PODMAN_EXTRA_ARGS", "opt=val", ImproperlyConfigured),
        ("RESOURCE_JWT_USER_ID", " eda ", "eda"),
        ("RESOURCE_JWT_USER_ID", ["eda"], ImproperlyConfigured),
        # EVENT_PERSISTENCE_DB_PORT should accept int and convert to str
        ("EVENT_PERSISTENCE_DB_PORT", 5432, "5432"),
        ("EVENT_PERSISTENCE_DB_PORT", "5432", "5432"),
        ("EVENT_PERSISTENCE_DB_PORT", " 5433 ", "5433"),
        ("EVENT_PERSISTENCE_DB_PORT", None, None),
    ],
)
def test_types(mock_settings, name, value, expected):
    mock_settings[name] = value
    if expected == ImproperlyConfigured:
        with pytest.raises(ImproperlyConfigured):
            post_loading(mock_settings)
    else:
        post_loading(mock_settings)
        assert mock_settings[name] == expected


@pytest.mark.parametrize(
    "resource_values",
    [
        {},
        {"K8S_CPU_REQUEST": "250m"},
        {"K8S_MEM_LIMIT": "200Mi"},
        {
            "K8S_CPU_REQUEST": "250m",
            "K8S_CPU_LIMIT": "500m",
            "K8S_MEM_REQUEST": "100Mi",
            "K8S_MEM_LIMIT": "200Mi",
        },
        {"K8S_CPU_REQUEST": "1", "K8S_CPU_LIMIT": "1000m"},
        {"K8S_MEM_REQUEST": "1Gi", "K8S_MEM_LIMIT": "1024Mi"},
        {"K8S_CPU_REQUEST": ".5", "K8S_CPU_LIMIT": "1."},
        {"K8S_MEM_REQUEST": "1e3", "K8S_MEM_LIMIT": "1E+3"},
    ],
)
def test_valid_k8s_resource_quantities(mock_settings, resource_values):
    """Unset and correctly ordered quantities pass settings validation."""
    for name, value in resource_values.items():
        mock_settings[name] = value

    post_loading(mock_settings)

    for name in (
        "K8S_CPU_REQUEST",
        "K8S_MEM_REQUEST",
        "K8S_CPU_LIMIT",
        "K8S_MEM_LIMIT",
    ):
        assert mock_settings[name] == resource_values.get(name)


@pytest.mark.parametrize(
    ("name", "value"),
    [
        ("K8S_CPU_REQUEST", "not-a-quantity"),
        ("K8S_CPU_REQUEST", "1_000"),
        ("K8S_MEM_REQUEST", "١"),
        ("K8S_MEM_LIMIT", "1e3Mi"),
        ("K8S_MEM_REQUEST", "NaN"),
        ("K8S_CPU_LIMIT", "Infinity"),
        ("K8S_MEM_LIMIT", "-1Gi"),
    ],
)
def test_invalid_k8s_resource_quantities(mock_settings, name, value):
    mock_settings[name] = value

    with pytest.raises(ImproperlyConfigured, match=name):
        post_loading(mock_settings)


@pytest.mark.parametrize(
    ("request_name", "request_value", "limit_name", "limit_value"),
    [
        ("K8S_CPU_REQUEST", "600m", "K8S_CPU_LIMIT", "500m"),
        ("K8S_MEM_REQUEST", "2Gi", "K8S_MEM_LIMIT", "1Gi"),
    ],
)
def test_k8s_resource_request_must_not_exceed_limit(
    mock_settings, request_name, request_value, limit_name, limit_value
):
    mock_settings[request_name] = request_value
    mock_settings[limit_name] = limit_value

    with pytest.raises(
        ImproperlyConfigured,
        match=f"{request_name} setting must not exceed {limit_name}",
    ):
        post_loading(mock_settings)


def test_optional_type_exception_msg(mock_settings):
    """Test exception message when an optional type error occurs."""
    mock_settings["WEBSOCKET_SSL_VERIFY"] = (
        123  # Use invalid type instead of string
    )
    with pytest.raises(
        ImproperlyConfigured,
        match="WEBSOCKET_SSL_VERIFY setting must be a bool or str",
    ):
        post_loading(mock_settings)


def test_union_type_exception_msg(mock_settings):
    """Test exception message when a union type error occurs."""
    mock_settings["WEBSOCKET_SSL_VERIFY"] = 123
    with pytest.raises(
        ImproperlyConfigured,
        match="WEBSOCKET_SSL_VERIFY setting must be a bool or str",
    ):
        post_loading(mock_settings)


def test_allow_local_resource_management(mock_settings):
    # default is False
    assert mock_settings.ALLOW_LOCAL_RESOURCE_MANAGEMENT is False


def test_websocket_worker_authentication_classes(mock_settings):
    """Test that websocket workers use only WebsocketJWTAuthentication."""
    mock_settings.WORKER_KIND = "websocket"
    post_loading(mock_settings)

    assert mock_settings.REST_FRAMEWORK["DEFAULT_AUTHENTICATION_CLASSES"] == [
        "aap_eda.api.authentication.WebsocketJWTAuthentication",
    ]


def test_non_websocket_worker_authentication_classes(mock_settings):
    """Test non-websocket workers use default authentication classes."""
    mock_settings.WORKER_KIND = "api"
    post_loading(mock_settings)

    # Should have the default authentication classes from core.py
    expected_classes = [
        "aap_eda.api.authentication.SessionAuthentication",
        "rest_framework.authentication.BasicAuthentication",
        "ansible_base.jwt_consumer.eda.auth.EDAJWTAuthentication",
    ]
    assert (
        mock_settings.REST_FRAMEWORK["DEFAULT_AUTHENTICATION_CLASSES"]
        == expected_classes
    )


def test_tls_defaults_are_true(mock_settings):
    assert mock_settings.ANSIBLE_BASE_JWT_VALIDATE_CERT is True
    assert mock_settings.RESOURCE_SERVER__VALIDATE_HTTPS is True


def test_tls_disabled_warning_in_production(mock_settings, caplog_factory):
    mock_settings.ANSIBLE_BASE_JWT_VALIDATE_CERT = False
    mock_settings.RESOURCE_SERVER = {
        "URL": "https://localhost",
        "SECRET_KEY": "",
        "VALIDATE_HTTPS": False,
    }
    mock_settings.DEBUG = False

    caplog = caplog_factory(
        logging.getLogger("aap_eda.settings.post_load"),
        level=logging.WARNING,
    )
    post_loading(mock_settings)

    assert "ANSIBLE_BASE_JWT_VALIDATE_CERT is False" in caplog.text
    assert "RESOURCE_SERVER__VALIDATE_HTTPS is False" in caplog.text


def test_tls_disabled_no_warning_in_debug(mock_settings, caplog_factory):
    mock_settings.ANSIBLE_BASE_JWT_VALIDATE_CERT = False
    mock_settings.RESOURCE_SERVER = {
        "URL": "https://localhost",
        "SECRET_KEY": "",
        "VALIDATE_HTTPS": False,
    }
    mock_settings.DEBUG = True

    caplog = caplog_factory(
        logging.getLogger("aap_eda.settings.post_load"),
        level=logging.WARNING,
    )
    post_loading(mock_settings)

    assert "ANSIBLE_BASE_JWT_VALIDATE_CERT is False" not in caplog.text
    assert "RESOURCE_SERVER__VALIDATE_HTTPS is False" not in caplog.text


def test_tls_enabled_no_warning(mock_settings, caplog_factory):
    mock_settings.DEBUG = False

    caplog = caplog_factory(
        logging.getLogger("aap_eda.settings.post_load"),
        level=logging.WARNING,
    )
    post_loading(mock_settings)

    assert "SECURITY WARNING" not in caplog.text
