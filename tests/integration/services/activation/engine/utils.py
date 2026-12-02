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
"""Common Utilities for Engine Tests."""

from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from unittest import mock

from freezegun import freeze_time

from aap_eda.core import models
from aap_eda.core.enums import ImagePullPolicy
from aap_eda.services.activation.db_log_handler import DBLogger
from aap_eda.services.activation.engine.common import (
    AnsibleRulebookCmdLine,
    ContainerRequest,
    Credential,
)
from aap_eda.services.activation.engine.kubernetes import Engine as K8sEngine
from aap_eda.services.activation.engine.podman import Engine as PodmanEngine


@dataclass
class InitData:
    activation: models.Activation
    activation_instance: models.RulebookProcess


def get_ansible_rulebook_cmdline(data: InitData):
    return AnsibleRulebookCmdLine(
        ws_url="ws://localhost:8000/api/eda/ws/ansible-rulebook",
        ws_ssl_verify="no",
        ws_token_url="http://localhost:8000/api/eda/v1/auth/token/refresh",
        ws_access_token="access",
        ws_refresh_token="refresh",
        id=data.activation.id,
        log_level="-v",
        heartbeat=5,
        parent_id=data.activation.id,
    )


def get_request(
    data: InitData,
    username: str,
    default_organization: models.Organization,
    image_url: str = "quay.io/ansible/ansible-rulebook:main",
    **kwargs,
):
    return ContainerRequest(
        name="test-request",
        image_url=image_url,
        rulebook_process_id=data.activation_instance.id,
        process_parent_id=data.activation.id,
        cmdline=get_ansible_rulebook_cmdline(data),
        credential=Credential(
            username=username,
            secret="secret",
            ssl_verify=True,
            organization=default_organization,
        ),
        ports=[("localhost", 8080)],
        mem_limit="8G",
        env_vars={"a": 1},
        extra_args={"b": 2},
        pull_policy=ImagePullPolicy.ALWAYS.value,
        **kwargs,
    )


# Fake container logs for update_logs tests. Each line is a tuple whose
# first two items are (text, seconds after LOG_BASE).
LOG_BASE = 1_800_000_000


def log_time(offset: float) -> datetime:
    return datetime.fromtimestamp(LOG_BASE, timezone.utc) + timedelta(
        seconds=offset
    )


def _visible(lines: list, now: float) -> list[tuple[str, datetime]]:
    return [(line[0], log_time(line[1])) for line in lines if line[1] <= now]


def _raw(text: str, ts: datetime) -> str:
    return f"{ts.isoformat().replace('+00:00', 'Z')} {text}"


class PodmanLogs:
    def __init__(self, activation_id: int, lines: list):
        self.lines = lines
        self.engine = PodmanEngine(
            _activation_id=str(activation_id), client=mock.Mock()
        )
        self.container = mock.Mock()
        self.engine.client.containers.get.return_value = self.container

    def poll(self, instance_id: int, now: float, during=None) -> None:
        def logs(**kwargs):
            if during:
                during()
            since = kwargs.get("since", 0)
            return [
                _raw(text, ts).encode()
                for text, ts in _visible(self.lines, now)
                if int(ts.timestamp()) >= since
            ]

        self.container.logs.side_effect = logs
        with freeze_time(log_time(now)):
            self.engine.update_logs("c", DBLogger(instance_id))


class K8sLogs:
    def __init__(self, activation_id: int, lines: list):
        self.lines = lines
        with mock.patch("builtins.open", mock.mock_open(read_data="aap-eda")):
            self.engine = K8sEngine(
                activation_id=str(activation_id),
                resource_prefix="activation",
                client=mock.Mock(),
            )
        pod = mock.Mock()
        pod.status.container_statuses = [mock.Mock()]
        self.engine._get_job_pod = mock.Mock(return_value=pod)

    def poll(self, instance_id: int, now: float, during=None) -> None:
        def read_log(**kwargs):
            if during:
                during()
            start = log_time(now) - timedelta(
                seconds=kwargs.get("since_seconds", 10**9)
            )
            return "\n".join(
                _raw(text, ts)
                for text, ts in _visible(self.lines, now)
                if ts >= start
            )

        read = self.engine.client.core_api.read_namespaced_pod_log
        read.side_effect = read_log
        with freeze_time(log_time(now)):
            self.engine.update_logs("job", DBLogger(instance_id))


LOG_ENGINES = {"podman": PodmanLogs, "k8s": K8sLogs}
