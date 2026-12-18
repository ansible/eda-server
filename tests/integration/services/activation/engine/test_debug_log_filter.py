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
"""DEBUG output is not stored unless STORE_DEBUG_LOGS (AAP-84681)."""

import logging
from collections import Counter

import pytest
from freezegun import freeze_time

from aap_eda.core import models
from aap_eda.core.utils.rulebook_process_logs import (
    extract_datetime_and_message_from_log_entry,
)
from aap_eda.services.activation.db_log_handler import DBLogger
from aap_eda.services.activation.tee_system_logger import (
    LOGGER as TEE_LOGGER,
    TeeSystemLogger,
)

from .utils import LOG_BASE, LOG_ENGINES, log_time

TS = "2026-12-02 03:16:11"
# (container line, seconds after LOG_BASE, shown only at DEBUG verbosity)
LINES = [
    (f"{TS},100 - ansible_rulebook.app - INFO - start", 0.10, False),
    (f"{TS},200 - ansible_rulebook.cli - DEBUG - signals", 0.20, True),
    (f"** {TS}.300000 [received event] ****", 0.30, True),
    ("Ruleset: probe", 0.30, True),
    ("{'i': 0}", 0.31, True),
    ("*" * 80, 0.32, True),
    (
        f"{TS},400 - ansible_rulebook.rule_set_runner - INFO - {{'a': 1,",
        0.40,
        False,
    ),
    (" 'b': 2}", 0.41, False),
    (f"{TS} 500 [main] DEBUG org.drools.Engine - received event", 0.50, True),
    (f"{TS},600 - drools.ruleset - DEBUG - Calling rule r1", 1.10, True),
    (f"{TS},700 - ansible_rulebook.app - INFO - later", 1.20, False),
    (f"** {TS}.800000 [debug] ****", 1.30, False),
    ("hello", 1.30, False),
    ("*" * 80, 1.31, False),
]
# 0.305 ends inside the event block, 0.405 inside the INFO record
POLLS = (0.305, 0.405, 0.9, 1.5)


def _stored_after_polls(data, engine_name, lines=LINES, polls=POLLS):
    instance = data.activation_instance
    engine = LOG_ENGINES[engine_name](data.activation.id, lines)
    for now in polls:
        engine.poll(instance.id, now)
    return Counter(
        models.RulebookProcessLog.objects.filter(
            activation_instance=instance
        ).values_list("log", flat=True)
    )


def _expected(include_debug: bool) -> Counter:
    # stored text is the line without its leading rulebook timestamp
    return Counter(
        extract_datetime_and_message_from_log_entry(text)[1]
        for text, _, debug in LINES
        if include_debug or not debug
    )


@pytest.mark.django_db
@pytest.mark.parametrize("engine_name", LOG_ENGINES)
def test_debug_lines_not_stored_by_default(init_kubernetes_data, engine_name):
    assert _stored_after_polls(init_kubernetes_data, engine_name) == (
        _expected(include_debug=False)
    )


@pytest.mark.django_db
@pytest.mark.parametrize("engine_name", LOG_ENGINES)
def test_debug_lines_stored_when_enabled(
    init_kubernetes_data, engine_name, settings
):
    settings.STORE_DEBUG_LOGS = True

    assert _stored_after_polls(init_kubernetes_data, engine_name) == (
        _expected(include_debug=True)
    )


@pytest.mark.django_db
def test_manager_message_after_debug_line_is_stored(init_kubernetes_data):
    instance = init_kubernetes_data.activation_instance
    logger = DBLogger(instance.id)

    logger.write(LINES[1][0], log_timestamp=LOG_BASE, rulebook_output=True)
    logger.write("Container c is running.", flush=True)

    assert list(
        models.RulebookProcessLog.objects.filter(
            activation_instance=instance
        ).values_list("log", flat=True)
    ) == ["Container c is running."]


@pytest.mark.django_db
@pytest.mark.parametrize("engine_name", LOG_ENGINES)
def test_debug_record_across_resume_second_keeps_its_tail(
    init_kubernetes_data, engine_name
):
    # Known limit: polls restart at the resume second, so continuation
    # lines of a DEBUG record that began in an earlier second arrive
    # without their first line and are stored.
    lines = [
        (f"{TS},950 - drools.ruleset - DEBUG - {{'a': 1,", 0.95, True),
        (" 'b': 2,", 1.01, True),
        (" 'c': 3}", 1.05, True),
        (f"{TS},990 - ansible_rulebook.app - INFO - later", 1.20, False),
    ]

    stored = _stored_after_polls(
        init_kubernetes_data, engine_name, lines, polls=(1.02, 1.5)
    )

    assert stored == Counter(
        ["'b': 2,", "'c': 3}", "ansible_rulebook.app - INFO - later"]
    )


@pytest.mark.django_db
def test_tee_logger_keeps_debug_lines_in_system_log(
    init_kubernetes_data, caplog_factory
):
    instance = init_kubernetes_data.activation_instance
    system_log = caplog_factory(TEE_LOGGER, level=logging.DEBUG)

    TeeSystemLogger(instance.id).write(
        LINES[1][0], flush=True, log_timestamp=LOG_BASE, rulebook_output=True
    )

    assert [r.levelname for r in system_log.records] == ["DEBUG"]
    assert not models.RulebookProcessLog.objects.filter(
        activation_instance=instance
    ).exists()


@pytest.mark.django_db
def test_podman_keeps_manager_messages_in_resume_second(init_kubernetes_data):
    instance = init_kubernetes_data.activation_instance
    with freeze_time(log_time(0.05)):
        DBLogger(instance.id).write("Container c is running.", flush=True)
    lines = [(f"{TS},100 - ansible_rulebook.app - INFO - start", 0.10, False)]

    stored = _stored_after_polls(
        init_kubernetes_data, "podman", lines, polls=(0.5, 0.9)
    )

    assert stored == Counter(
        ["Container c is running.", "ansible_rulebook.app - INFO - start"]
    )
