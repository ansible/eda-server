#  Copyright 2026 Red Hat, Inc.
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
"""Log collection keeps working after a log purge (AAP-104121)."""

from collections import Counter
from datetime import datetime, timedelta, timezone
from unittest import mock

import pytest
from freezegun import freeze_time

from aap_eda.core import models
from aap_eda.core.utils import delete_log_util
from aap_eda.core.utils.delete_log_util import delete_logs_older_than
from aap_eda.services.activation.db_log_handler import DBLogger
from aap_eda.services.activation.engine.kubernetes import Engine as K8sEngine
from aap_eda.services.activation.engine.podman import Engine as PodmanEngine

# Container lines as (text, seconds after BASE). L1/L2 are stored by the
# first poll (resume second BASE). L2b predates PURGE but shares its
# second and is never polled before it. L3-L7 arrive after the purge.
BASE = 1_800_000_000
LINES = [
    ("L1", 0.1),
    ("L2", 0.5),
    ("L2b", 1.02),
    ("L3", 1.2),
    ("L4", 1.6),
    ("L5", 1.9),
    ("L6", 2.3),
    ("L7", 2.7),
]
POLLS_AFTER_PURGE = (1.7, 2.5, 3.0)
FIRST_POLL = 0.6
PURGE = 1.05  # boundary past the resume second
PURGE_IN_RESUME_SECOND = 0.7


def _at(offset: float) -> datetime:
    return datetime.fromtimestamp(BASE, timezone.utc) + timedelta(
        seconds=offset
    )


def _visible(now: float) -> list[tuple[str, datetime]]:
    return [(text, _at(off)) for text, off in LINES if off <= now]


def _raw(text: str, ts: datetime) -> str:
    return f"{ts.isoformat().replace('+00:00', 'Z')} {text}"


class _Podman:
    def __init__(self, activation_id: int):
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
                for text, ts in _visible(now)
                if int(ts.timestamp()) >= since
            ]

        self.container.logs.side_effect = logs
        with freeze_time(_at(now)):
            self.engine.update_logs("c", DBLogger(instance_id))


class _K8s:
    def __init__(self, activation_id: int):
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
            start = _at(now) - timedelta(
                seconds=kwargs.get("since_seconds", 10**9)
            )
            return "\n".join(
                _raw(text, ts) for text, ts in _visible(now) if ts >= start
            )

        read = self.engine.client.core_api.read_namespaced_pod_log
        read.side_effect = read_log
        with freeze_time(_at(now)):
            self.engine.update_logs("job", DBLogger(instance_id))


ENGINES = {"podman": _Podman, "k8s": _K8s}


def _stored(instance: models.RulebookProcess) -> tuple[Counter, int]:
    logs = models.RulebookProcessLog.objects.filter(
        activation_instance=instance
    ).values_list("log", flat=True)
    markers = [log for log in logs if log.startswith("Purged ")]
    return Counter(log for log in logs if log not in markers), len(markers)


ALL = Counter(["L1", "L2", "L2b", "L3", "L4", "L5", "L6", "L7"])
CUTOFFS = pytest.mark.parametrize(
    "use_cutoff", [False, True], ids=["purge_all", "cutoff_at_purge"]
)


def _run(
    data,
    engine_name,
    cutoff,
    purge_at=PURGE,
    first_poll=True,
    racing_poll=None,
    polls_after=POLLS_AFTER_PURGE,
):
    instance = data.activation_instance
    engine = ENGINES[engine_name](data.activation.id)
    if first_poll:
        engine.poll(instance.id, FIRST_POLL)
    else:
        instance.log_read_at = None
        instance.save(update_fields=["log_read_at"])
        DBLogger(instance.id).write(
            "Starting container", flush=True, log_timestamp=BASE
        )
    purge_one = delete_log_util._purge_process_logs

    def poll_then_purge(process, options):
        # a poll lands after the batch fetch, before this process is purged
        if racing_poll is not None:
            engine.poll(instance.id, racing_poll)
        return purge_one(process, options)

    with (
        freeze_time(_at(purge_at)),
        mock.patch.object(
            delete_log_util, "_purge_process_logs", poll_then_purge
        ),
    ):
        delete_logs_older_than(cutoff, purge_all_logs=cutoff is None)
    for now in polls_after:
        engine.poll(instance.id, now)
    return _stored(instance)


@pytest.mark.django_db
@pytest.mark.parametrize("engine_name", ENGINES)
@CUTOFFS
def test_poll_after_purge_stores_new_lines_once(
    init_kubernetes_data, engine_name, use_cutoff
):
    cutoff = _at(PURGE) if use_cutoff else None

    logs, markers = _run(init_kubernetes_data, engine_name, cutoff)

    # L2b predates the boundary but shares its second, so it is kept.
    assert (logs, markers) == (ALL - Counter(["L1", "L2"]), 1)


@pytest.mark.django_db
@pytest.mark.parametrize("engine_name", ENGINES)
@CUTOFFS
def test_purge_inside_resume_second_rereads_that_second(
    init_kubernetes_data, engine_name, use_cutoff
):
    cutoff = _at(PURGE_IN_RESUME_SECOND) if use_cutoff else None

    logs, markers = _run(
        init_kubernetes_data,
        engine_name,
        cutoff,
        purge_at=PURGE_IN_RESUME_SECOND,
    )

    # Known limit: the resume second is re-read, so L1/L2 come back once.
    assert (logs, markers) == (ALL, 1)


@pytest.mark.django_db
@pytest.mark.parametrize("engine_name", ENGINES)
def test_poll_after_purge_with_past_cutoff(init_kubernetes_data, engine_name):
    instance = init_kubernetes_data.activation_instance
    models.RulebookProcessLog.objects.create(
        activation_instance=instance, log="L0", log_timestamp=BASE - 100
    )

    logs, markers = _run(init_kubernetes_data, engine_name, _at(-50))

    assert (logs, markers) == (ALL, 1)


@pytest.mark.django_db
@pytest.mark.parametrize("engine_name", ENGINES)
def test_poll_after_purge_all_before_first_read(
    init_kubernetes_data, engine_name
):
    logs, markers = _run(
        init_kubernetes_data, engine_name, None, first_poll=False
    )

    assert (logs, markers) == (ALL, 1)


@pytest.mark.django_db
@pytest.mark.parametrize("engine_name", ENGINES)
@CUTOFFS
def test_poll_racing_purge_does_not_strand_marker(
    init_kubernetes_data, engine_name, use_cutoff
):
    # After the batch fetch, a poll stores L2b-L5 and moves log_read_at
    # into BASE + 1, the second just below the boundary's (BASE + 2).
    purge_at = 2.05
    cutoff = _at(purge_at) if use_cutoff else None

    logs, markers = _run(
        init_kubernetes_data,
        engine_name,
        cutoff,
        purge_at=purge_at,
        racing_poll=1.95,
        polls_after=(2.5, 3.0),
    )

    assert (logs, markers) == (Counter(["L6", "L7"]), 1)


@pytest.mark.django_db
@pytest.mark.parametrize("engine_name", ENGINES)
@CUTOFFS
def test_poll_spanning_purge_keeps_cursor_forward(
    init_kubernetes_data, engine_name, use_cutoff
):
    # The poll reads log_read_at (BASE + 1), the purge commits while it
    # fetches lines, then the poll saves an older cursor (BASE + 1.9) that
    # puts the marker (BASE + 1) back inside the resume second.
    instance = init_kubernetes_data.activation_instance
    engine = ENGINES[engine_name](init_kubernetes_data.activation.id)
    engine.poll(instance.id, 1.3)
    purge_at = 2.05
    cutoff = _at(purge_at) if use_cutoff else None

    def purge():
        with freeze_time(_at(purge_at)):
            delete_logs_older_than(cutoff, purge_all_logs=cutoff is None)

    engine.poll(instance.id, 1.95, during=purge)
    for now in (2.5, 3.0):
        engine.poll(instance.id, now)

    # Known limit: the in-flight poll writes back pre-cutoff lines it
    # fetched; which ones depends on how each engine dedups its cursor.
    written_back = {"podman": ["L4", "L5"], "k8s": ["L2b", "L3", "L4", "L5"]}
    expected = Counter(written_back[engine_name] + ["L6", "L7"])
    assert _stored(instance) == (expected, 1)
