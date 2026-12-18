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

import os
from datetime import datetime, timedelta, timezone
from unittest import mock

import pytest
from freezegun import freeze_time
from kubernetes import client as k8sclient
from kubernetes.client.rest import ApiException
from kubernetes.config.config_exception import ConfigException

from aap_eda.core import models
from aap_eda.core.enums import ActivationStatus, ProcessParentType
from aap_eda.services.activation.db_log_handler import DBLogger
from aap_eda.services.activation.engine.common import LogHandler
from aap_eda.services.activation.engine.exceptions import (
    ContainerCleanupError,
    ContainerEngineError,
    ContainerEngineInitError,
    ContainerImagePullError,
    ContainerNotFoundError,
    ContainerStartError,
)
from aap_eda.services.activation.engine.kubernetes import (
    IMAGE_PULL_BACK_OFF,
    IMAGE_PULL_ERROR,
    INVALID_IMAGE_NAME,
    JOB_DELETE_VERIFY_TIMEOUT,
    K8S_API_RETRIES,
    Engine,
    get_k8s_client,
)

from .utils import get_request


@pytest.fixture
def mock_log_handler():
    return mock.MagicMock(spec=LogHandler)


def get_container_state(phase: str):
    if phase == "Running":
        return k8sclient.V1ContainerState(
            running=k8sclient.V1ContainerStateRunning()
        )

    if phase == "Pending":
        return k8sclient.V1ContainerState(
            waiting=k8sclient.V1ContainerStateWaiting(
                message="waiting_message",
                reason="too many things",
            )
        )

    if phase == "Failed":
        return k8sclient.V1ContainerState(
            terminated=k8sclient.V1ContainerStateTerminated(
                exit_code=1,
                reason="bad things happened",
            )
        )

    if phase == "Succeeded":
        return k8sclient.V1ContainerState(
            terminated=k8sclient.V1ContainerStateTerminated(
                exit_code=0,
            )
        )


def get_pod(phase: str):
    return k8sclient.V1Pod(
        metadata=k8sclient.V1ObjectMeta(
            name="job_name",
            namespace="aap-eda",
        ),
        status=k8sclient.V1PodStatus(
            container_statuses=[
                k8sclient.V1ContainerStatus(
                    name="container-status",
                    ready=True,
                    image="test_image",
                    image_id="test_image_id",
                    state=get_container_state(phase),
                    restart_count=0,
                )
            ],
            phase=phase,
        ),
    )


def get_stream_event(phase: str):
    pod = get_pod(phase)

    event = {}
    event["object"] = pod
    return [event]


def get_bad_pending_stream_event(reason: str):
    pod = k8sclient.V1Pod(
        metadata=k8sclient.V1ObjectMeta(
            name="job_name",
            namespace="aap-eda",
        ),
        status=k8sclient.V1PodStatus(
            container_statuses=[
                k8sclient.V1ContainerStatus(
                    name="container-status",
                    ready=True,
                    image="test_image",
                    image_id="test_image_id",
                    state=k8sclient.V1ContainerState(
                        waiting=k8sclient.V1ContainerStateWaiting(
                            message="waiting_message",
                            reason=reason,
                        )
                    ),
                    restart_count=0,
                )
            ],
            phase="Pending",
        ),
    )

    event = {}
    event["object"] = pod
    return [event]


def get_pod_statuses(container_status: str):
    if container_status == "running":
        return [
            k8sclient.V1ContainerStatus(
                name="container-status",
                ready=True,
                image="test_image",
                image_id="test_image_id",
                state=k8sclient.V1ContainerState(
                    running=k8sclient.V1ContainerStateRunning()
                ),
                restart_count=0,
            )
        ]
    elif container_status == "terminated":
        return [
            k8sclient.V1ContainerStatus(
                name="container-status",
                ready=True,
                image="test_image",
                image_id="test_image_id",
                state=k8sclient.V1ContainerState(
                    terminated=k8sclient.V1ContainerStateTerminated(
                        exit_code=0,
                    )
                ),
                restart_count=0,
            )
        ]
    else:
        return [
            k8sclient.V1ContainerStatus(
                name="container-status",
                ready=True,
                image="test_image",
                image_id="test_image_id",
                state=k8sclient.V1ContainerState(
                    waiting=k8sclient.V1ContainerStateWaiting(
                        message="waiting_message",
                        reason="too many things",
                    )
                ),
                restart_count=0,
            )
        ]


def get_pod_statuses_with_exit_code(exit_code: int):
    return [
        k8sclient.V1ContainerStatus(
            name="container-status",
            ready=True,
            image="test_image",
            image_id="test_image_id",
            state=k8sclient.V1ContainerState(
                terminated=k8sclient.V1ContainerStateTerminated(
                    exit_code=exit_code,
                )
            ),
            restart_count=0,
        )
    ]


@pytest.fixture
def kubernetes_engine(init_kubernetes_data):
    activation_id = init_kubernetes_data.activation.id
    with mock.patch("builtins.open", mock.mock_open(read_data="aap-eda")):
        engine = Engine(
            activation_id=str(activation_id),
            resource_prefix=ProcessParentType.ACTIVATION,
            client=mock.Mock(),
        )

        yield engine


@pytest.mark.parametrize(
    "resource_prefixes",
    [
        {ProcessParentType.ACTIVATION: "activation"},
    ],
)
@pytest.mark.django_db
def test_engine_init(init_kubernetes_data, resource_prefixes):
    activation_id = init_kubernetes_data.activation.id
    with mock.patch("builtins.open", mock.mock_open(read_data="aap-eda")):
        for prefix in resource_prefixes:
            engine = Engine(
                activation_id=str(activation_id),
                resource_prefix=prefix,
                client=mock.Mock(),
            )

            assert engine.namespace == "aap-eda"
            assert (
                engine.secret_name
                == f"{resource_prefixes[prefix]}-secret-{activation_id}"
            )


@pytest.mark.django_db
def test_engine_init_with_exception(init_kubernetes_data):
    activation_id = init_kubernetes_data.activation.id
    with pytest.raises(
        ContainerEngineInitError,
        match=(
            "Cannot determine control-plane namespace: "
            "/var/run/secrets/kubernetes.io/serviceaccount/namespace "
            "does not exist."
        ),
    ):
        Engine(
            activation_id=str(activation_id),
            resource_prefix=ProcessParentType.ACTIVATION,
            client=mock.Mock(),
        )


def test_get_k8s_client():
    with mock.patch("kubernetes.config.load_incluster_config"):
        client = get_k8s_client()

        assert client is not None
        assert client.batch_api is not None
        assert client.core_api is not None
        assert client.network_api is not None


def test_get_k8s_client_exception():
    def raise_config_exception(*args, **kwargs):
        raise ConfigException("Config error")

    with mock.patch(
        "kubernetes.config.load_incluster_config",
        side_effect=raise_config_exception,
    ):
        with pytest.raises(ContainerEngineInitError, match="Config error"):
            get_k8s_client()


@pytest.mark.django_db
def test_engine_start_applies_k8s_pod_metadata(
    init_kubernetes_data,
    kubernetes_engine,
    default_organization: models.Organization,
):
    """Assert Job pod template sets ServiceAccount, labels, annotations."""
    engine = kubernetes_engine
    request = get_request(
        init_kubernetes_data,
        "admin",
        default_organization,
        k8s_service_name=init_kubernetes_data.activation.k8s_service_name,
        k8s_pod_service_account_name="eda-workload",
        k8s_pod_labels={"cost-centre": "cba"},
        k8s_pod_annotations={"example.com/audit": "true"},
        k8s_pod_node_selector={"kubernetes.io/os": "linux"},
    )
    log_handler = DBLogger(init_kubernetes_data.activation_instance.id)
    created_body = None

    def capture_job(namespace, body):
        nonlocal created_body
        created_body = body
        return mock.Mock()

    with mock.patch(
        "aap_eda.services.activation.engine.kubernetes.watch"
    ) as watch_mock:
        watch_mock.Watch.return_value.stream.return_value = iter(
            [{"object": get_pod("Running"), "type": "MODIFIED"}]
        )
        with mock.patch.object(engine.client, "core_api") as core_api_mock:
            core_api_mock.list_namespaced_service.return_value.items = None
            with mock.patch.object(
                engine.client.batch_api,
                "create_namespaced_job",
                side_effect=capture_job,
            ):
                engine.start(request, log_handler)

    spec = created_body.spec.template.spec
    assert spec.service_account_name == "eda-workload"
    labels = created_body.spec.template.metadata.labels
    assert labels["app"] == "eda"
    assert labels["job-name"] == engine.job_name
    assert labels["cost-centre"] == "cba"
    assert (
        created_body.spec.template.metadata.annotations["example.com/audit"]
        == "true"
    )
    assert spec.node_selector == {"kubernetes.io/os": "linux"}


@pytest.mark.parametrize(
    "mem_request,cpu_request,mem_limit,cpu_limit",
    [
        ("100Mi", "250m", "200Mi", "500m"),
        ("100Mi", None, None, None),
        (None, "250m", None, None),
        (None, None, "200Mi", "500m"),
    ],
    ids=[
        "requests-and-limits",
        "memory-request-only",
        "cpu-request-only",
        "limits-only",
    ],
)
@pytest.mark.django_db
def test_engine_start_applies_k8s_resource_requirements(
    init_kubernetes_data,
    kubernetes_engine,
    default_organization: models.Organization,
    mem_request,
    cpu_request,
    mem_limit,
    cpu_limit,
):
    """Assert Job container sets the configured resource requirements."""
    engine = kubernetes_engine
    request = get_request(
        init_kubernetes_data,
        "admin",
        default_organization,
        k8s_service_name=init_kubernetes_data.activation.k8s_service_name,
        k8s_mem_request=mem_request,
        k8s_cpu_request=cpu_request,
        k8s_mem_limit=mem_limit,
        k8s_cpu_limit=cpu_limit,
    )
    log_handler = DBLogger(init_kubernetes_data.activation_instance.id)
    created_body = None

    def capture_job(namespace, body):
        nonlocal created_body
        created_body = body
        return mock.Mock()

    with mock.patch(
        "aap_eda.services.activation.engine.kubernetes.watch"
    ) as watch_mock:
        watch_mock.Watch.return_value.stream.return_value = iter(
            [{"object": get_pod("Running"), "type": "MODIFIED"}]
        )
        with mock.patch.object(engine.client, "core_api") as core_api_mock:
            core_api_mock.list_namespaced_service.return_value.items = None
            with mock.patch.object(
                engine.client.batch_api,
                "create_namespaced_job",
                side_effect=capture_job,
            ):
                engine.start(request, log_handler)

    container = created_body.spec.template.spec.containers[0]
    assert container.resources is not None
    expected_requests = {
        key: value
        for key, value in {
            "memory": mem_request,
            "cpu": cpu_request,
        }.items()
        if value
    } or None
    expected_limits = {
        key: value
        for key, value in {
            "memory": mem_limit,
            "cpu": cpu_limit,
        }.items()
        if value
    } or None
    assert container.resources.requests == expected_requests
    assert container.resources.limits == expected_limits


@pytest.mark.django_db
def test_engine_start_no_resource_requirements_by_default(
    init_kubernetes_data,
    kubernetes_engine,
    default_organization: models.Organization,
):
    """Assert no resource requirements when settings are None."""
    engine = kubernetes_engine
    request = get_request(
        init_kubernetes_data,
        "admin",
        default_organization,
        k8s_service_name=init_kubernetes_data.activation.k8s_service_name,
        k8s_mem_request=None,
        k8s_cpu_request=None,
        k8s_mem_limit=None,
        k8s_cpu_limit=None,
    )
    log_handler = DBLogger(init_kubernetes_data.activation_instance.id)
    created_body = None

    def capture_job(namespace, body):
        nonlocal created_body
        created_body = body
        return mock.Mock()

    with mock.patch(
        "aap_eda.services.activation.engine.kubernetes.watch"
    ) as watch_mock:
        watch_mock.Watch.return_value.stream.return_value = iter(
            [{"object": get_pod("Running"), "type": "MODIFIED"}]
        )
        with mock.patch.object(engine.client, "core_api") as core_api_mock:
            core_api_mock.list_namespaced_service.return_value.items = None
            with mock.patch.object(
                engine.client.batch_api,
                "create_namespaced_job",
                side_effect=capture_job,
            ):
                engine.start(request, log_handler)

    container = created_body.spec.template.spec.containers[0]
    assert container.resources is None


@pytest.mark.django_db
def test_engine_start(
    init_kubernetes_data,
    kubernetes_engine,
    default_organization: models.Organization,
):
    engine = kubernetes_engine
    request = get_request(
        init_kubernetes_data,
        "admin",
        default_organization,
        k8s_service_name=init_kubernetes_data.activation.k8s_service_name,
    )
    log_handler = DBLogger(init_kubernetes_data.activation_instance.id)

    with mock.patch(
        "aap_eda.services.activation.engine.kubernetes.watch"
    ) as watch_mock:
        watch_mock.Watch.return_value.stream.return_value = iter(
            [{"object": get_pod("Running"), "type": "MODIFIED"}]
        )
        with mock.patch.object(engine.client, "core_api") as core_api_mock:
            core_api_mock.list_namespaced_service.return_value.items = None
            engine.start(request, log_handler)

    assert engine.job_name == (
        f"activation-job-{init_kubernetes_data.activation.id}-"
        f"{init_kubernetes_data.activation_instance.id}"
    )
    assert engine.pod_name == (
        f"activation-pod-{init_kubernetes_data.activation.id}-"
        f"{init_kubernetes_data.activation_instance.id}"
    )

    assert models.RulebookProcessLog.objects.count() == 6
    assert models.RulebookProcessLog.objects.last().log.endswith(
        f"Job {engine.job_name} is running"
    )


@pytest.mark.django_db
def test_engine_start_with_create_job_exception(
    init_kubernetes_data,
    kubernetes_engine,
    default_organization: models.Organization,
):
    engine = kubernetes_engine
    request = get_request(
        init_kubernetes_data,
        "admin",
        default_organization,
        k8s_service_name=init_kubernetes_data.activation.k8s_service_name,
    )
    log_handler = DBLogger(init_kubernetes_data.activation_instance.id)

    def raise_api_error(*args, **kwargs):
        raise ApiException("Job create error")

    with mock.patch.object(engine.client, "batch_api") as batch_api_mock:
        batch_api_mock.create_namespaced_job.side_effect = raise_api_error
        with mock.patch.object(engine, "cleanup") as cleanup_mock:
            with pytest.raises(ContainerEngineError):
                engine.start(request, log_handler)
                cleanup_mock.assert_called_once()


@pytest.mark.django_db
def test_engine_start_with_pod_status(
    init_kubernetes_data,
    kubernetes_engine,
    default_organization: models.Organization,
):
    engine = kubernetes_engine
    request = get_request(
        init_kubernetes_data,
        "admin",
        default_organization,
        k8s_service_name=init_kubernetes_data.activation.k8s_service_name,
    )
    log_handler = DBLogger(init_kubernetes_data.activation_instance.id)

    with mock.patch.object(engine.client, "core_api") as core_api_mock:
        core_api_mock.list_namespaced_service.return_value.items = None
        with mock.patch(
            "aap_eda.services.activation.engine.kubernetes.watch"
        ) as watch_mock:
            watcher = mock.Mock()
            watch_mock.Watch.return_value = watcher
            for phase in ["Running", "Succeeded"]:
                watcher.stream.return_value = get_stream_event(phase)
                engine.start(request, log_handler)

                assert models.RulebookProcessLog.objects.last().log.endswith(
                    f"Job {engine.job_name} is running"
                )

            watcher.stream.return_value = get_stream_event("Unknown")
            with pytest.raises(ContainerStartError):
                with mock.patch.object(engine, "cleanup") as cleanup_mock:
                    engine.start(request, log_handler)
                    cleanup_mock.assert_called_once()


@pytest.mark.parametrize(
    "image_reasons",
    [
        {INVALID_IMAGE_NAME: ContainerImagePullError},
        {IMAGE_PULL_ERROR: ContainerImagePullError},
        {IMAGE_PULL_BACK_OFF: ContainerImagePullError},
    ],
)
@pytest.mark.django_db
def test_engine_start_with_invalid_image_exception(
    init_kubernetes_data,
    kubernetes_engine,
    image_reasons,
    default_organization: models.Organization,
):
    engine = kubernetes_engine
    request = get_request(
        init_kubernetes_data,
        "admin",
        default_organization,
        k8s_service_name=init_kubernetes_data.activation.k8s_service_name,
    )
    log_handler = DBLogger(init_kubernetes_data.activation_instance.id)

    with mock.patch(
        "aap_eda.services.activation.engine.kubernetes.watch"
    ) as watch_mock:
        watcher = mock.Mock()
        watch_mock.Watch.return_value = watcher
        for reason in image_reasons:
            watcher.stream.return_value = get_bad_pending_stream_event(reason)
            with pytest.raises(image_reasons[reason]):
                with mock.patch.object(engine, "cleanup") as cleanup_mock:
                    engine.start(request, log_handler)
                    cleanup_mock.assert_called_once()


@pytest.mark.parametrize(
    "container_statuses",
    [
        {"running": ActivationStatus.RUNNING},
        {"terminated": ActivationStatus.COMPLETED},
        {"unknown": ActivationStatus.ERROR},
    ],
)
@pytest.mark.django_db
def test_get_status(kubernetes_engine, container_statuses):
    engine = kubernetes_engine
    pod_mock = mock.Mock()

    with mock.patch.object(
        engine, "_get_job_pod", mock.Mock(return_value=pod_mock)
    ):
        for key in container_statuses:
            pod_mock.status.container_statuses = get_pod_statuses(key)
            pod_status = engine.get_status("container_id")

            assert pod_status.status == container_statuses[key]


@pytest.mark.parametrize(
    "exit_codes",
    [
        {0: ActivationStatus.COMPLETED},
        {1: ActivationStatus.FAILED},
        {2: ActivationStatus.FAILED},
        {137: ActivationStatus.FAILED},
        {143: ActivationStatus.FAILED},
    ],
)
@pytest.mark.django_db
def test_get_status_with_exit_codes(kubernetes_engine, exit_codes):
    engine = kubernetes_engine
    pod_mock = mock.Mock()

    with mock.patch.object(
        engine, "_get_job_pod", mock.Mock(return_value=pod_mock)
    ):
        for code in exit_codes:
            pod_mock.status.container_statuses = (
                get_pod_statuses_with_exit_code(code)
            )
            pod_status = engine.get_status("container_id")

            assert pod_status.status == exit_codes[code]


@pytest.mark.django_db
def test_delete_secret(init_kubernetes_data, kubernetes_engine):
    engine = kubernetes_engine
    log_handler = DBLogger(init_kubernetes_data.activation_instance.id)
    status_mock = mock.Mock()

    with mock.patch.object(engine.client, "core_api") as core_api_mock:
        status_mock.status = "Success"
        core_api_mock.delete_namespaced_secret.return_value = status_mock
        engine._delete_secret(log_handler)

        assert models.RulebookProcessLog.objects.last().log.endswith(
            f"Secret {engine.secret_name} is deleted."
        )

        status_mock.status = "Fail"
        status_mock.reason = "Not found"
        engine._delete_secret(log_handler)

        assert models.RulebookProcessLog.objects.last().log.endswith(
            f"Failed to delete secret {engine.secret_name}: "
            f"status: {status_mock.status}"
            f"reason: {status_mock.reason}"
        )

    def raise_api_error(*args, **kwargs):
        raise ApiException("Secret delete error")

    with mock.patch.object(engine.client, "core_api") as core_api_mock:
        core_api_mock.delete_namespaced_secret.side_effect = raise_api_error

        with pytest.raises(ContainerCleanupError):
            engine._delete_secret(log_handler)


@pytest.mark.django_db
def test_delete_service(init_kubernetes_data, kubernetes_engine):
    engine = kubernetes_engine
    engine.job_name = "activation-job"
    log_handler = DBLogger(init_kubernetes_data.activation_instance.id)
    service_name = "eda-service"
    service_mock = mock.Mock()
    service_mock.metadata.name = service_name

    with mock.patch.object(engine.client, "core_api") as core_api_mock:
        core_api_mock.list_namespaced_service.return_value.items = [
            service_mock
        ]
        engine._delete_services(log_handler)

        core_api_mock.delete_namespaced_service.assert_called_once()

        assert models.RulebookProcessLog.objects.last().log.endswith(
            f"Service {service_name} is deleted."
        )

    with mock.patch.object(engine.client, "core_api") as core_api_mock:
        core_api_mock.list_namespaced_service.return_value.items = [
            service_mock
        ]

        def raise_api_error(*args, **kwargs):
            raise ApiException("Container delete failed")

        core_api_mock.delete_namespaced_service.side_effect = raise_api_error

        with pytest.raises(ContainerCleanupError):
            engine._delete_services(log_handler)


@mock.patch("aap_eda.services.activation.engine.kubernetes.watch.Watch")
@pytest.mark.django_db
def test_delete_job(mock_watch, init_kubernetes_data, kubernetes_engine):
    engine = kubernetes_engine
    job_name = "eda-job"
    engine.job_name = job_name
    log_handler = DBLogger(init_kubernetes_data.activation_instance.id)

    job_mock = mock.Mock()
    job_mock.metadata.name = job_name

    with (
        mock.patch.object(engine.client, "batch_api") as batch_api_mock,
        mock.patch.object(engine, "_verify_job_deleted"),
    ):
        batch_api_mock.list_namespaced_job.return_value.items = [job_mock]
        mock_watch.return_value.stream.return_value = [{"type": "DELETED"}]
        with mock.patch.object(
            engine, "_get_resource_version", return_value="1"
        ):
            engine._delete_job(log_handler)

        batch_api_mock.delete_namespaced_job.assert_called_once()

    with (
        mock.patch.object(engine.client, "batch_api") as batch_api_mock,
        mock.patch.object(engine, "_verify_job_deleted"),
    ):
        batch_api_mock.list_namespaced_job.return_value.items = None
        engine._delete_job(log_handler)

        assert models.RulebookProcessLog.objects.last().log.endswith(
            f"Job {job_name} is cleaned up."
        )

    event = {"type": "DELETED"}
    with (
        mock.patch.object(engine.client, "batch_api") as batch_api_mock,
        mock.patch.object(engine, "_verify_job_deleted"),
    ):
        batch_api_mock.list_namespaced_job.return_value.items = [job_mock]
        mock_watch.return_value.stream.return_value = [event]
        with mock.patch.object(
            engine, "_get_resource_version", return_value="1"
        ):
            engine._delete_job(log_handler)

        log_messages = [
            record.log for record in models.RulebookProcessLog.objects.all()
        ]
        assert f"Pod '{job_name}' is deleted." in log_messages


@pytest.mark.django_db
def test_delete_job_with_exception(init_kubernetes_data, kubernetes_engine):
    engine = kubernetes_engine
    job_name = "eda-job"
    engine.job_name = job_name
    log_handler = DBLogger(init_kubernetes_data.activation_instance.id)

    job_mock = mock.Mock()
    job_mock.metadata.name = job_name

    with mock.patch.object(engine.client, "batch_api") as batch_api_mock:
        batch_api_mock.list_namespaced_job.return_value.items = [job_mock]
        batch_api_mock.delete_namespaced_job.return_value.status = "Failure"

        with pytest.raises(ContainerCleanupError):
            engine._delete_job(log_handler)

    def raise_api_error(*args, **kwargs):
        raise ApiException("Container not found")

    with mock.patch.object(engine.client, "batch_api") as batch_api_mock:
        batch_api_mock.list_namespaced_job.side_effect = raise_api_error

        with pytest.raises(ContainerCleanupError):
            engine._delete_job(log_handler)


@pytest.mark.django_db
def test_get_resource_version_without_pods(kubernetes_engine):
    engine = kubernetes_engine
    engine.job_name = "test-job"
    engine.client.core_api.list_namespaced_pod.return_value.items = []

    assert engine._get_resource_version() is None


@pytest.mark.django_db
def test_verify_job_deleted_waits_for_resources(kubernetes_engine):
    engine = kubernetes_engine
    engine.job_name = "test-job"
    engine.client.batch_api.list_namespaced_job.side_effect = [
        mock.Mock(items=[mock.Mock()]),
        mock.Mock(items=[]),
    ]
    engine.client.core_api.list_namespaced_pod.return_value.items = []

    with mock.patch(
        "aap_eda.services.activation.engine.kubernetes.time.sleep"
    ) as sleep:
        engine._verify_job_deleted()

    sleep.assert_called_once_with(1)
    assert engine.client.batch_api.list_namespaced_job.call_count == 2


@pytest.mark.parametrize("remaining_resource", ["job", "pod"])
@pytest.mark.django_db
def test_verify_job_deleted_times_out_on_remaining_resource(
    kubernetes_engine, remaining_resource
):
    engine = kubernetes_engine
    engine.job_name = "test-job"
    engine.client.batch_api.list_namespaced_job.return_value.items = (
        [mock.Mock()] if remaining_resource == "job" else []
    )
    engine.client.core_api.list_namespaced_pod.return_value.items = (
        [mock.Mock()] if remaining_resource == "pod" else []
    )

    with (
        mock.patch(
            "aap_eda.services.activation.engine.kubernetes.time.monotonic",
            side_effect=[0, JOB_DELETE_VERIFY_TIMEOUT],
        ),
        mock.patch(
            "aap_eda.services.activation.engine.kubernetes.time.sleep"
        ) as sleep,
    ):
        with pytest.raises(ContainerCleanupError, match="still exists"):
            engine._verify_job_deleted()

    sleep.assert_not_called()


@pytest.mark.django_db
def test_cleanup_orig(init_kubernetes_data, kubernetes_engine):
    engine = kubernetes_engine
    log_handler = DBLogger(init_kubernetes_data.activation_instance.id)
    job_name = "eda-job"

    with mock.patch.object(engine, "_delete_secret") as secret_mock:
        with mock.patch.object(engine, "_delete_services") as services_mock:
            with mock.patch.object(engine, "_delete_job") as job_mock:
                engine.cleanup(job_name, log_handler)
                secret_mock.assert_called_once()
                services_mock.assert_called_once()
                job_mock.assert_called_once()


@mock.patch("aap_eda.services.activation.engine.kubernetes.watch.Watch")
@pytest.mark.django_db
def test_pod_cleanup_exception_handling(
    mock_watch, init_kubernetes_data, kubernetes_engine
):
    engine = kubernetes_engine
    log_handler = DBLogger(init_kubernetes_data.activation_instance.id)
    job_name = "test-job"
    engine.job_name = job_name

    job_mock = mock.Mock()
    job_mock.metadata.name = job_name

    with (
        mock.patch.object(engine.client, "batch_api") as batch_api_mock,
        mock.patch.object(engine, "_verify_job_deleted"),
    ):
        batch_api_mock.list_namespaced_job.return_value.items = [job_mock]

        # Test 404 handling
        mock_watch.return_value.stream.side_effect = ApiException(status=404)
        engine._delete_job(log_handler)

        log_msg = (
            "Pod 'test-job' not found (404), assuming it's already deleted."
        )
        assert models.RulebookProcessLog.objects.last().log.endswith(log_msg)

        # Test non-transient API error (400 is not in
        # K8S_API_TRANSIENT_STATUS_CODES so it raises immediately)
        mock_watch.return_value.stream.side_effect = ApiException(status=400)
        with pytest.raises(ContainerCleanupError):
            engine._delete_job(log_handler)

        assert models.RulebookProcessLog.objects.last().log.startswith(
            "Error while waiting for deletion:"
        )

        # Verify watcher.stop() always called
        mock_watch.reset_mock()
        mock_watch.return_value.stream.side_effect = ConfigException(
            "Config error"
        )
        with pytest.raises(ConfigException):
            engine._delete_job(log_handler)

        mock_watch.return_value.stop.assert_called_once()


@mock.patch("aap_eda.services.activation.engine.kubernetes.watch.Watch")
@pytest.mark.django_db
def test_engine_start_applies_k8s_pod_tolerations(
    mock_watch,
    init_kubernetes_data,
    kubernetes_engine,
    default_organization,
):
    engine = kubernetes_engine
    tolerations = [
        {
            "key": "dedicated",
            "operator": "Equal",
            "value": "eda",
            "effect": "NoSchedule",
        },
        {
            "key": "node.kubernetes.io/unreachable",
            "operator": "Exists",
            "effect": "NoExecute",
            "tolerationSeconds": 300,
        },
    ]
    request = get_request(
        init_kubernetes_data,
        "test-user",
        default_organization,
        k8s_pod_tolerations=tolerations,
    )
    log_handler = mock.MagicMock(spec=LogHandler)

    mock_watch.return_value.stream.return_value = iter(
        [
            {
                "object": get_pod("Running"),
                "type": "MODIFIED",
            }
        ]
    )

    with mock.patch.object(engine.client, "batch_api") as batch_api:
        with mock.patch.object(engine.client, "core_api") as core_api:
            svc_mock = core_api.list_namespaced_service
            svc_mock.return_value.items = None
            engine.start(request, log_handler)

            call_kwargs = batch_api.create_namespaced_job.call_args
            job_body = call_kwargs.kwargs.get(
                "body", call_kwargs[1].get("body")
            )
            pod_spec = job_body.spec.template.spec
            assert pod_spec.tolerations is not None
            assert len(pod_spec.tolerations) == 2
            assert pod_spec.tolerations[0].key == "dedicated"
            assert pod_spec.tolerations[0].operator == "Equal"
            assert pod_spec.tolerations[0].value == "eda"
            assert pod_spec.tolerations[0].effect == "NoSchedule"
            assert pod_spec.tolerations[1].key == (
                "node.kubernetes.io/unreachable"
            )
            assert pod_spec.tolerations[1].operator == "Exists"
            assert pod_spec.tolerations[1].toleration_seconds == 300


@mock.patch("aap_eda.services.activation.engine.kubernetes.watch.Watch")
@pytest.mark.django_db
def test_engine_start_no_tolerations_by_default(
    mock_watch,
    init_kubernetes_data,
    kubernetes_engine,
    default_organization,
):
    engine = kubernetes_engine
    request = get_request(
        init_kubernetes_data,
        "test-user",
        default_organization,
    )
    log_handler = mock.MagicMock(spec=LogHandler)

    mock_watch.return_value.stream.return_value = iter(
        [
            {
                "object": get_pod("Running"),
                "type": "MODIFIED",
            }
        ]
    )

    with mock.patch.object(engine.client, "batch_api") as batch_api:
        with mock.patch.object(engine.client, "core_api") as core_api:
            svc_mock = core_api.list_namespaced_service
            svc_mock.return_value.items = None
            engine.start(request, log_handler)

            call_kwargs = batch_api.create_namespaced_job.call_args
            job_body = call_kwargs.kwargs.get(
                "body", call_kwargs[1].get("body")
            )
            pod_spec = job_body.spec.template.spec
            assert pod_spec.tolerations is None


@pytest.mark.django_db
def test_get_job_pod_returns_pod_on_success(kubernetes_engine):
    """_get_job_pod returns the first pod when the API call succeeds."""
    engine = kubernetes_engine
    expected_pod = get_pod("Running")

    engine.client.core_api.list_namespaced_pod.return_value = mock.Mock(
        items=[expected_pod]
    )

    result = engine._get_job_pod("test-job")
    assert result == expected_pod


@pytest.mark.django_db
def test_get_job_pod_raises_not_found_when_no_pods(kubernetes_engine):
    """_get_job_pod raises ContainerNotFoundError when no pods match."""
    engine = kubernetes_engine

    engine.client.core_api.list_namespaced_pod.return_value = mock.Mock(
        items=[]
    )

    with pytest.raises(ContainerNotFoundError, match="not found"):
        engine._get_job_pod("test-job")


@pytest.mark.django_db
def test_get_job_pod_raises_engine_error_on_404(kubernetes_engine):
    """_get_job_pod raises ContainerEngineError on HTTP 404 (non-transient)."""
    engine = kubernetes_engine

    engine.client.core_api.list_namespaced_pod.side_effect = ApiException(
        status=404, reason="Not Found"
    )

    with pytest.raises(ContainerEngineError):
        engine._get_job_pod("test-job")
    assert engine.client.core_api.list_namespaced_pod.call_count == 1


@pytest.mark.django_db
def test_get_job_pod_raises_engine_error_on_non_transient(
    kubernetes_engine,
):
    """_get_job_pod raises ContainerEngineError on non-transient."""
    engine = kubernetes_engine

    engine.client.core_api.list_namespaced_pod.side_effect = ApiException(
        status=422, reason="Unprocessable Entity"
    )

    with pytest.raises(ContainerEngineError):
        engine._get_job_pod("test-job")
    assert engine.client.core_api.list_namespaced_pod.call_count == 1


@pytest.mark.django_db
@mock.patch("aap_eda.services.activation.engine.kubernetes.time.sleep")
def test_call_k8s_api_retries_on_transient_errors(
    sleep_mock, kubernetes_engine
):
    """_call_k8s_api retries on transient HTTP errors before failing."""
    engine = kubernetes_engine
    func = mock.Mock(
        side_effect=ApiException(status=500, reason="Server Error")
    )

    with pytest.raises(ContainerEngineError, match="retries"):
        engine._call_k8s_api(func, description="test call")

    assert func.call_count == K8S_API_RETRIES
    assert sleep_mock.call_count == K8S_API_RETRIES - 1


@pytest.mark.django_db
@mock.patch("aap_eda.services.activation.engine.kubernetes.time.sleep")
def test_call_k8s_api_succeeds_after_transient_error(
    sleep_mock, kubernetes_engine
):
    """_call_k8s_api recovers when a transient error is followed by success."""
    engine = kubernetes_engine
    func = mock.Mock(
        side_effect=[
            ApiException(status=500, reason="Server Error"),
            "result",
        ]
    )

    result = engine._call_k8s_api(func, description="test call")
    assert result == "result"
    assert func.call_count == 2


@pytest.mark.django_db
def test_call_k8s_api_raises_immediately_on_non_transient(
    kubernetes_engine,
):
    """_call_k8s_api raises error_cls immediately on non-transient errors."""
    engine = kubernetes_engine
    func = mock.Mock(
        side_effect=ApiException(status=422, reason="Unprocessable")
    )

    with pytest.raises(ContainerStartError):
        engine._call_k8s_api(
            func,
            error_cls=ContainerStartError,
            description="test",
        )
    assert func.call_count == 1


@pytest.mark.django_db
@mock.patch(
    "aap_eda.services.activation.engine.kubernetes.get_k8s_client",
)
@mock.patch("aap_eda.services.activation.engine.kubernetes.time.sleep")
def test_call_k8s_api_refreshes_client_on_401(
    sleep_mock, get_client_mock, kubernetes_engine
):
    """_call_k8s_api refreshes the K8s client on 401 before retrying."""
    engine = kubernetes_engine
    func = mock.Mock(
        side_effect=[
            ApiException(status=401, reason="Unauthorized"),
            "ok",
        ]
    )
    get_client_mock.return_value = mock.Mock()

    result = engine._call_k8s_api(func, description="test call")
    assert result == "ok"
    get_client_mock.assert_called_once()


@pytest.mark.django_db
@mock.patch("aap_eda.services.activation.engine.kubernetes.time.sleep")
def test_call_k8s_api_uses_custom_error_cls(sleep_mock, kubernetes_engine):
    """_call_k8s_api raises the specified error_cls after retries."""
    engine = kubernetes_engine
    func = mock.Mock(
        side_effect=ApiException(status=503, reason="Unavailable")
    )

    with pytest.raises(ContainerCleanupError, match="retries"):
        engine._call_k8s_api(
            func,
            error_cls=ContainerCleanupError,
            description="cleanup",
        )


@pytest.mark.django_db
@mock.patch("aap_eda.services.activation.engine.kubernetes.time.sleep")
def test_get_job_pod_retries_on_transient_errors(
    sleep_mock, kubernetes_engine
):
    """_get_job_pod retries via _call_k8s_api on transient errors."""
    engine = kubernetes_engine

    engine.client.core_api.list_namespaced_pod.side_effect = ApiException(
        status=500, reason="Internal Server Error"
    )

    with pytest.raises(ContainerEngineError, match="retries"):
        engine._get_job_pod("test-job")

    call_count = engine.client.core_api.list_namespaced_pod.call_count
    assert call_count == K8S_API_RETRIES


@pytest.mark.django_db
@mock.patch("aap_eda.services.activation.engine.kubernetes.time.sleep")
def test_delete_job_retries_on_transient_errors(
    sleep_mock, init_kubernetes_data, kubernetes_engine
):
    """_delete_job retries list_namespaced_job on transient errors."""
    engine = kubernetes_engine
    engine.job_name = "test-job"
    log_handler = DBLogger(init_kubernetes_data.activation_instance.id)

    engine.client.batch_api.list_namespaced_job.side_effect = ApiException(
        status=401, reason="Unauthorized"
    )

    with pytest.raises(ContainerCleanupError, match="retries"):
        engine._delete_job(log_handler)

    call_count = engine.client.batch_api.list_namespaced_job.call_count
    assert call_count == K8S_API_RETRIES


@pytest.mark.django_db
def test_refresh_client_keeps_old_on_failure(kubernetes_engine):
    """_refresh_client keeps the existing client when init fails."""
    engine = kubernetes_engine
    original_client = engine.client

    with mock.patch(
        "aap_eda.services.activation.engine.kubernetes.get_k8s_client",
        side_effect=ContainerEngineInitError("init failed"),
    ):
        engine._refresh_client()

    assert engine.client is original_client


@mock.patch("aap_eda.services.activation.engine.kubernetes.watch.Watch")
@mock.patch("aap_eda.services.activation.engine.kubernetes.time.sleep")
@pytest.mark.django_db
def test_watch_pod_deletion_retries_on_transient(
    sleep_mock,
    mock_watch,
    init_kubernetes_data,
    kubernetes_engine,
):
    """_watch_pod_deletion retries then raises on transient errors."""
    engine = kubernetes_engine
    engine.job_name = "test-job"
    log_handler = DBLogger(init_kubernetes_data.activation_instance.id)

    mock_watch.return_value.stream.side_effect = ApiException(status=503)

    with mock.patch.object(
        engine, "_get_resource_version", return_value="999"
    ):
        with pytest.raises(ContainerCleanupError, match="retries"):
            engine._watch_pod_deletion(log_handler, resource_version="1")

    assert mock_watch.return_value.stream.call_count == K8S_API_RETRIES
    assert mock_watch.return_value.stop.call_count == K8S_API_RETRIES


@mock.patch("aap_eda.services.activation.engine.kubernetes.watch.Watch")
@pytest.mark.django_db
def test_delete_job_verifies_when_pods_disappear_before_watch_retry(
    mock_watch, init_kubernetes_data, kubernetes_engine
):
    """No retry watch is needed, but Job and Pod deletion is verified."""
    engine = kubernetes_engine
    engine.job_name = "test-job"
    log_handler = DBLogger(init_kubernetes_data.activation_instance.id)
    job = mock.Mock(metadata=mock.Mock(name="test-job"))
    engine.client.batch_api.list_namespaced_job.side_effect = [
        mock.Mock(items=[job]),
        mock.Mock(items=[]),
    ]
    engine.client.core_api.list_namespaced_pod.return_value.items = []
    mock_watch.return_value.stream.return_value = iter([])

    with mock.patch.object(
        engine, "_get_resource_version", side_effect=["1", None]
    ) as get_version:
        engine._delete_job(log_handler)

    assert get_version.call_count == 2
    assert mock_watch.return_value.stream.call_count == 1
    assert mock_watch.return_value.stop.call_count == 2
    assert engine.client.batch_api.list_namespaced_job.call_count == 2
    engine.client.core_api.list_namespaced_pod.assert_called_once()


@mock.patch("aap_eda.services.activation.engine.kubernetes.watch.Watch")
@pytest.mark.django_db
def test_watch_pod_deletion_retries_with_available_resource_version(
    mock_watch, init_kubernetes_data, kubernetes_engine
):
    engine = kubernetes_engine
    engine.job_name = "test-job"
    log_handler = DBLogger(init_kubernetes_data.activation_instance.id)
    mock_watch.return_value.stream.side_effect = [
        iter([]),
        iter([{"type": "DELETED"}]),
    ]

    with mock.patch.object(engine, "_get_resource_version", return_value="2"):
        engine._watch_pod_deletion(log_handler, resource_version="1")

    assert mock_watch.return_value.stream.call_count == 2
    assert (
        mock_watch.return_value.stream.call_args_list[1].kwargs[
            "resource_version"
        ]
        == "2"
    )
    assert mock_watch.return_value.stop.call_count == 2


@mock.patch("aap_eda.services.activation.engine.kubernetes.watch.Watch")
@mock.patch("aap_eda.services.activation.engine.kubernetes.time.sleep")
@pytest.mark.django_db
def test_wait_for_pod_to_start_retries_on_transient(
    sleep_mock,
    mock_watch,
    init_kubernetes_data,
    kubernetes_engine,
):
    """_wait_for_pod_to_start retries then raises on transient errors."""
    engine = kubernetes_engine
    engine.job_name = "test-job"
    engine.pod_name = "test-pod"
    log_handler = DBLogger(init_kubernetes_data.activation_instance.id)

    mock_watch.return_value.stream.side_effect = ApiException(status=500)

    with pytest.raises(ContainerStartError, match="retries"):
        engine._wait_for_pod_to_start(log_handler)

    assert mock_watch.return_value.stream.call_count == K8S_API_RETRIES


@mock.patch("aap_eda.services.activation.engine.kubernetes.watch.Watch")
@pytest.mark.django_db
def test_wait_for_pod_to_start_raises_on_non_transient(
    mock_watch,
    init_kubernetes_data,
    kubernetes_engine,
):
    """_wait_for_pod_to_start raises immediately on non-transient."""
    engine = kubernetes_engine
    engine.job_name = "test-job"
    engine.pod_name = "test-pod"
    log_handler = DBLogger(init_kubernetes_data.activation_instance.id)

    mock_watch.return_value.stream.side_effect = ApiException(status=400)

    with pytest.raises(ContainerStartError, match="failed with error"):
        engine._wait_for_pod_to_start(log_handler)

    assert mock_watch.return_value.stream.call_count == 1


@mock.patch("aap_eda.services.activation.engine.kubernetes.watch.Watch")
@mock.patch("aap_eda.services.activation.engine.kubernetes.time.sleep")
@pytest.mark.django_db
def test_watch_pod_deletion_timeout_without_deleted_event(
    sleep_mock,
    mock_watch,
    init_kubernetes_data,
    kubernetes_engine,
):
    """_watch_pod_deletion raises ContainerCleanupError when watch times out
    without receiving a DELETED event across all retries."""
    engine = kubernetes_engine
    engine.job_name = "test-job"
    log_handler = DBLogger(init_kubernetes_data.activation_instance.id)

    mock_watch.return_value.stream.return_value = iter(
        [
            {"type": "MODIFIED"},
        ]
    )

    with mock.patch.object(
        engine, "_get_resource_version", return_value="999"
    ):
        with pytest.raises(ContainerCleanupError, match="attempts"):
            engine._watch_pod_deletion(log_handler, resource_version="1")

    assert mock_watch.return_value.stream.call_count == K8S_API_RETRIES
    assert mock_watch.return_value.stop.call_count == K8S_API_RETRIES


@mock.patch("aap_eda.services.activation.engine.kubernetes.watch.Watch")
@pytest.mark.django_db
def test_watch_pod_deletion_empty_stream_retries(
    mock_watch,
    init_kubernetes_data,
    kubernetes_engine,
):
    """_watch_pod_deletion retries when the watch stream ends without any
    events (simulating a pure timeout with no events)."""
    engine = kubernetes_engine
    engine.job_name = "test-job"
    log_handler = DBLogger(init_kubernetes_data.activation_instance.id)

    mock_watch.return_value.stream.return_value = iter([])

    with mock.patch.object(
        engine, "_get_resource_version", return_value="999"
    ):
        with pytest.raises(ContainerCleanupError, match="attempts"):
            engine._watch_pod_deletion(log_handler, resource_version="1")

    assert mock_watch.return_value.stream.call_count == K8S_API_RETRIES


@mock.patch("aap_eda.services.activation.engine.kubernetes.watch.Watch")
@pytest.mark.django_db
def test_watch_pod_deletion_success_on_deleted_event(
    mock_watch,
    init_kubernetes_data,
    kubernetes_engine,
):
    """_watch_pod_deletion returns successfully when a DELETED event
    is received."""
    engine = kubernetes_engine
    engine.job_name = "test-job"
    log_handler = DBLogger(init_kubernetes_data.activation_instance.id)

    mock_watch.return_value.stream.return_value = iter(
        [
            {"type": "MODIFIED"},
            {"type": "DELETED"},
        ]
    )

    engine._watch_pod_deletion(log_handler, resource_version="1")

    assert mock_watch.return_value.stream.call_count == 1
    log_messages = [
        record.log for record in models.RulebookProcessLog.objects.all()
    ]
    assert f"Pod '{engine.job_name}' is deleted." in log_messages
    assert f"Job {engine.job_name} is cleaned up." in log_messages


@pytest.mark.django_db
def test_process_pod_start_event_pending(kubernetes_engine):
    """_process_pod_start_event returns False for Pending."""
    engine = kubernetes_engine
    event = {"object": get_pod("Pending")}
    assert engine._process_pod_start_event(event) is False


@pytest.mark.django_db
def test_process_pod_start_event_unknown_raises(kubernetes_engine):
    """_process_pod_start_event raises for Unknown phase."""
    engine = kubernetes_engine
    pod = k8sclient.V1Pod(
        metadata=k8sclient.V1ObjectMeta(name="test-pod", namespace="aap-eda"),
        status=k8sclient.V1PodStatus(
            phase="Unknown",
            container_statuses=None,
        ),
    )
    event = {"object": pod}

    with pytest.raises(ContainerStartError, match="Unknown"):
        engine._process_pod_start_event(event)


@pytest.mark.django_db
def test_process_pod_start_event_unrecognized(kubernetes_engine):
    """_process_pod_start_event returns False for unrecognized phase."""
    engine = kubernetes_engine
    pod = k8sclient.V1Pod(
        metadata=k8sclient.V1ObjectMeta(name="test-pod", namespace="aap-eda"),
        status=k8sclient.V1PodStatus(
            phase="SomeOtherPhase",
            container_statuses=None,
        ),
    )
    event = {"object": pod}
    assert engine._process_pod_start_event(event) is False


# --- Namespace-aware engine tests ---


@pytest.mark.django_db
def test_set_namespace_with_env_override_defers_access_check(
    init_kubernetes_data,
):
    """An override does not block lifecycle operations at construction."""
    mock_client = mock.Mock()
    mock_client.batch_api.list_namespaced_job.return_value = None

    with mock.patch.dict(
        "os.environ",
        {"EDA_CONTAINER_GROUP_DEFAULT_NAMESPACE": "eda-activations"},
    ):
        engine = Engine(
            activation_id=str(init_kubernetes_data.activation.id),
            resource_prefix="activation",
            client=mock_client,
        )
        assert engine.namespace == "eda-activations"
        mock_client.batch_api.list_namespaced_job.assert_not_called()


@pytest.mark.django_db
def test_set_namespace_without_env_skips_verification(init_kubernetes_data):
    """Without env override, _set_namespace does not probe K8s."""
    mock_client = mock.Mock()
    env = {
        k: v
        for k, v in os.environ.items()
        if k != "EDA_CONTAINER_GROUP_DEFAULT_NAMESPACE"
    }
    with mock.patch.dict("os.environ", env, clear=True):
        with mock.patch("builtins.open", mock.mock_open(read_data="aap-eda")):
            engine = Engine(
                activation_id=str(init_kubernetes_data.activation.id),
                resource_prefix="activation",
                client=mock_client,
            )
            assert engine.namespace == "aap-eda"
            mock_client.batch_api.list_namespaced_job.assert_not_called()


@pytest.mark.django_db
def test_start_with_env_override_verifies_access(
    init_kubernetes_data, mock_log_handler, default_organization
):
    """Starting a new Job verifies the configured target namespace."""
    request = get_request(
        init_kubernetes_data,
        "tester",
        default_organization,
    )
    mock_client = mock.Mock()
    mock_client.batch_api.list_namespaced_job.return_value = None
    with mock.patch.dict(
        "os.environ",
        {"EDA_CONTAINER_GROUP_DEFAULT_NAMESPACE": "eda-activations"},
    ):
        engine = Engine(
            activation_id=str(init_kubernetes_data.activation.id),
            resource_prefix="activation",
            client=mock_client,
        )

    with (
        mock.patch.object(engine, "_create_job"),
        mock.patch.object(engine, "_wait_for_pod_to_start"),
        mock.patch.object(engine, "_create_service"),
    ):
        engine.start(request, mock_log_handler)

    mock_client.batch_api.list_namespaced_job.assert_called_once_with(
        namespace="eda-activations",
        limit=1,
    )


@pytest.mark.django_db
def test_start_with_inaccessible_env_override_raises(
    init_kubernetes_data, mock_log_handler, default_organization
):
    """An inaccessible configured target fails before Job creation."""
    request = get_request(
        init_kubernetes_data,
        "tester",
        default_organization,
    )
    mock_client = mock.Mock()
    mock_client.batch_api.list_namespaced_job.side_effect = ApiException(
        status=403, reason="Forbidden"
    )
    with mock.patch.dict(
        "os.environ",
        {"EDA_CONTAINER_GROUP_DEFAULT_NAMESPACE": "forbidden-ns"},
    ):
        engine = Engine(
            activation_id=str(init_kubernetes_data.activation.id),
            resource_prefix="activation",
            client=mock_client,
        )
        with mock.patch.object(engine, "_create_job") as create_job:
            with pytest.raises(
                ContainerEngineInitError, match="not accessible"
            ):
                engine.start(request, mock_log_handler)

    create_job.assert_not_called()


@pytest.mark.django_db
def test_start_uses_make_job_name(
    init_kubernetes_data, mock_log_handler, default_organization
):
    """Engine.start() builds deterministic Job name."""
    mock_client = mock.Mock()
    env = {
        k: v
        for k, v in os.environ.items()
        if k != "EDA_CONTAINER_GROUP_DEFAULT_NAMESPACE"
    }
    with mock.patch.dict("os.environ", env, clear=True):
        with mock.patch("builtins.open", mock.mock_open(read_data="aap-eda")):
            engine = Engine(
                activation_id=str(init_kubernetes_data.activation.id),
                resource_prefix="activation",
                client=mock_client,
            )

    request = get_request(
        init_kubernetes_data,
        "tester",
        default_organization,
    )

    with (
        mock.patch.object(engine, "_create_job"),
        mock.patch.object(engine, "_wait_for_pod_to_start"),
        mock.patch.object(engine, "_create_service"),
    ):
        engine.start(request, mock_log_handler)

    act_id = init_kubernetes_data.activation.id
    proc_id = init_kubernetes_data.activation_instance.id
    expected_name = f"activation-job-{act_id}-{proc_id}"
    assert engine.job_name == expected_name


@pytest.fixture
def mock_db_log_handler():
    # update_logs calls DBLogger.clear_log_write_from, which LogHandler lacks
    return mock.MagicMock(spec=DBLogger)


UPDATE_LOGS_NOW = datetime(2026, 6, 25, 12, 0, 0, tzinfo=timezone.utc)


def _k8s_log_line(dt: datetime, content: str) -> str:
    return f"{dt.strftime('%Y-%m-%dT%H:%M:%S.%fZ')} {content}"


def _run_update_logs(engine, log_handler, log_at, log=""):
    log_handler.get_log_read_at.return_value = log_at
    engine.client.core_api.read_namespaced_pod_log.return_value = log
    with (
        mock.patch.object(
            engine, "_get_job_pod", mock.Mock(return_value=get_pod("Running"))
        ),
        freeze_time(UPDATE_LOGS_NOW),
    ):
        engine.update_logs("job_name", log_handler)
    return engine.client.core_api.read_namespaced_pod_log.call_args.kwargs


@pytest.mark.django_db
def test_update_logs_first_poll_reads_whole_log(
    kubernetes_engine, mock_db_log_handler
):
    kwargs = _run_update_logs(kubernetes_engine, mock_db_log_handler, None)

    assert kwargs == {
        "name": "job_name",
        "namespace": "aap-eda",
        "timestamps": True,
    }
    mock_db_log_handler.clear_log_write_from.assert_not_called()


@pytest.mark.parametrize(
    "gap",
    [
        pytest.param(timedelta(seconds=30), id="seconds"),
        pytest.param(timedelta(days=1, minutes=5), id="one_day_five_min"),
        pytest.param(timedelta(days=3, hours=2), id="multi_day"),
    ],
)
@pytest.mark.django_db
def test_update_logs_since_seconds_covers_whole_gap(
    kubernetes_engine, mock_db_log_handler, gap
):
    log_at = UPDATE_LOGS_NOW - gap

    kwargs = _run_update_logs(kubernetes_engine, mock_db_log_handler, log_at)

    # one extra second; the overlapped lines are dropped by update_logs
    assert kwargs["since_seconds"] == int(gap.total_seconds()) + 1
    mock_db_log_handler.clear_log_write_from.assert_called_once_with(
        int(log_at.timestamp())
    )


@pytest.mark.django_db
def test_update_logs_skips_lines_older_than_log_read_at(
    kubernetes_engine, mock_db_log_handler
):
    log_at = UPDATE_LOGS_NOW - timedelta(seconds=10)
    newest = UPDATE_LOGS_NOW - timedelta(seconds=5)
    log = "\n".join(
        [
            _k8s_log_line(log_at - timedelta(seconds=1), "already stored"),
            _k8s_log_line(log_at, "same second"),
            _k8s_log_line(newest, "new line"),
        ]
    )

    _run_update_logs(kubernetes_engine, mock_db_log_handler, log_at, log)

    assert mock_db_log_handler.write.call_args_list == [
        mock.call(
            lines="same second",
            flush=False,
            timestamp=False,
            rulebook_output=True,
            log_timestamp=int(log_at.timestamp()),
        ),
        mock.call(
            lines="new line",
            flush=False,
            timestamp=False,
            rulebook_output=True,
            log_timestamp=int(newest.timestamp()),
        ),
    ]
    mock_db_log_handler.flush.assert_called_once()
    mock_db_log_handler.set_log_read_at.assert_called_once_with(newest)
