#  Copyright 2025 Red Hat, Inc.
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
import re
import types
import uuid
from decimal import Decimal, DecimalException
from typing import Optional, Union, get_args, get_origin, get_type_hints

from django.core.exceptions import ImproperlyConfigured
from dynaconf import Dynaconf
from kubernetes.utils.quantity import parse_quantity

from aap_eda import utils
from aap_eda.core.enums import RulebookProcessLogLevel

from . import defaults

logger = logging.getLogger(__name__)

MAX_PG_IDENTIFIER_LENGTH = 63
DEFAULT_RULEBOOK_QUEUE_NAME = "activation"
K8S_QUANTITY_RE = re.compile(
    r"[+-]?(?:[0-9]+(?:\.[0-9]*)?|\.[0-9]+)"
    r"(?:Ki|Mi|Gi|Ti|Pi|Ei|n|u|m|k|M|G|T|P|E|[eE][+-]?[0-9]+)?"
)


def _normalize_queue_name(name: str) -> str:
    """Normalize a queue name to fit PostgreSQL's 63-byte identifier limit.

    Short names are returned unchanged. Names exceeding the limit are
    replaced with a deterministic UUID5-based name and a warning is logged.
    """
    if len(name) <= MAX_PG_IDENTIFIER_LENGTH:
        return name
    normalized = f"eda-{uuid.uuid5(uuid.NAMESPACE_OID, name)}"
    logger.warning(
        "Queue name '%s' exceeds %d characters; changed into '%s'.",
        name,
        MAX_PG_IDENTIFIER_LENGTH,
        normalized,
    )
    return normalized


def _warn_tls_verification_disabled(settings: Dynaconf) -> None:
    if settings.get("DEBUG", False):
        return

    if not settings.get("ANSIBLE_BASE_JWT_VALIDATE_CERT", True):
        logger.warning(
            "SECURITY WARNING: ANSIBLE_BASE_JWT_VALIDATE_CERT is False. "
            "TLS certificate verification is disabled for JWT key "
            "endpoints. This is unsafe for production. Set "
            "ANSIBLE_BASE_JWT_VALIDATE_CERT=True and configure a "
            "CA bundle instead."
        )

    if not settings.get("RESOURCE_SERVER", {}).get("VALIDATE_HTTPS", True):
        logger.warning(
            "SECURITY WARNING: RESOURCE_SERVER__VALIDATE_HTTPS is False. "
            "TLS certificate verification is disabled for resource server "
            "communication. This is unsafe for production. Set "
            "RESOURCE_SERVER__VALIDATE_HTTPS=True and configure a "
            "CA bundle instead."
        )


def _get_secret_key(settings: Dynaconf) -> str:
    secret_key = settings.get("SECRET_KEY")
    secret_key_file = settings.get("SECRET_KEY_FILE")
    if secret_key and secret_key_file:
        raise ImproperlyConfigured(
            'Settings parameters "SECRET_KEY" and "SECRET_KEY_FILE"'
            " are mutually exclusive."
        )
    if secret_key:
        return secret_key
    if secret_key_file:
        with open(secret_key_file) as fp:
            return fp.read().strip()
    raise ImproperlyConfigured(
        'Either "SECRET_KEY" or "SECRET_KEY_FILE" settings'
        " parameters must be set."
    )


def get_boolean(settings: Dynaconf, name: str, default=False) -> bool:
    value = settings.get(name, default)
    if isinstance(value, str):
        value = utils.str_to_bool(value)
    if not isinstance(value, bool):
        raise ImproperlyConfigured("{name} setting must be a boolean value.")
    return value


def _get_list_from_str(settings: Dynaconf, name: str) -> list:
    value = settings.get(name, [])
    if isinstance(value, str):
        value = value.split(",")
    if not isinstance(value, list):
        raise ImproperlyConfigured(
            f"{name} setting must be a list or comma separated string."
        )
    return value


def _get_stripped_str(settings: Dynaconf, name: str) -> str:
    value = settings.get(name)
    if value:
        return value.strip()
    return value


def _get_int(settings: Dynaconf, name: str) -> int:
    try:
        return int(settings.get(name))
    except (ValueError, TypeError):
        raise ImproperlyConfigured(f"{name} setting must be an interger.")


def _get_url_end_slash(settings: Dynaconf, name: str) -> str:
    value = settings.get(name)
    if not isinstance(value, Optional[str]):
        raise ImproperlyConfigured(f"{name} setting must be a string.")
    if value:
        return value.rstrip("/") + "/"
    return value


# Database
# https://docs.djangoproject.com/en/5.2/ref/settings/#databases


def _get_databases_settings(settings: Dynaconf) -> dict:
    databases = settings.get("DATABASES", {})
    if databases and "default" not in databases:
        raise ImproperlyConfigured(
            "DATABASES settings must contain a 'default' key"
        )

    if not databases:
        databases["default"] = {
            "ENGINE": "django.db.backends.postgresql",
            "HOST": settings.get("DB_HOST", "127.0.0.1"),
            "PORT": settings.get("DB_PORT", 5432),
            "USER": settings.get("DB_USER", "postgres"),
            "PASSWORD": settings.get("DB_PASSWORD"),
            "NAME": settings.get("DB_NAME", "eda"),
            "CONN_MAX_AGE": settings.get("CONN_MAX_AGE", 600),
            "CONN_HEALTH_CHECKS": settings.get("CONN_HEALTH_CHECKS", True),
            "OPTIONS": {
                "sslmode": settings.get("PGSSLMODE", default="allow"),
                "sslcert": settings.get("PGSSLCERT", default=""),
                "sslkey": settings.get("PGSSLKEY", default=""),
                "sslrootcert": settings.get("PGSSLROOTCERT", default=""),
            },
        }
    return databases


def _config_authentication_backends():
    from django.conf import settings as djsettings

    backend = (
        "ansible_base.lib.backends.prefixed_user_auth.PrefixedUserAuthBackend"
    )
    backends = djsettings.AUTHENTICATION_BACKENDS or []
    if backend not in backends:
        backends.append(backend)
    return backends


# For backwards compatibility, from the old value "-v" to the new value "info"
def get_rulebook_process_log_level(
    settings: Dynaconf,
) -> RulebookProcessLogLevel:
    log_level = settings.ANSIBLE_RULEBOOK_LOG_LEVEL
    if log_level is None:
        return RulebookProcessLogLevel.ERROR
    if log_level.lower() == "-v":
        return RulebookProcessLogLevel.INFO
    if log_level.lower() == "-vv":
        return RulebookProcessLogLevel.DEBUG
    if log_level not in RulebookProcessLogLevel.values():
        raise ImproperlyConfigured(
            f"Invalid log level '{log_level}' for ANSIBLE_RULEBOOK_LOG_LEVEL"
            f" setting. Valid values are: {RulebookProcessLogLevel.values()}"
        )
    return RulebookProcessLogLevel(log_level)


def _get_spectacular_settings(settings: Dynaconf) -> dict:
    return {
        "TITLE": "Event Driven Ansible API",
        "VERSION": utils.get_package_version("aap-eda"),
        "SERVE_INCLUDE_SCHEMA": False,
        "SCHEMA_PATH_PREFIX": f"/{settings.API_PREFIX}/v[0-9]",
        "SCHEMA_PATH_PREFIX_TRIM": True,
        "SERVERS": [{"url": f"/{settings.API_PREFIX}/v1"}],
        "GET_LIB_DOC_EXCLUDES": (
            "ansible_base.api_documentation.customizations."
            "get_dab_lib_doc_excludes"
        ),
        "PREPROCESSING_HOOKS": [
            "aap_eda.api.openapi.preprocess_filter_api_routes"
        ],
        "POSTPROCESSING_HOOKS": [
            "drf_spectacular.hooks.postprocess_schema_enums",
            (
                "ansible_base.api_documentation.postprocessing_hooks."
                "add_x_ai_description"
            ),
            (
                "ansible_base.api_documentation.clean_text_schema_hooks."
                "inject_clean_text_pattern_components"
            ),
            "aap_eda.api.openapi.inject_clean_text_pattern_components",
            "aap_eda.api.openapi.remove_optional_rule_engine_credential_id",
        ],
        "GENERIC_ADDITIONAL_PROPERTIES": "bool",
    }


STREAM_HANDLER = "logging.StreamHandler"


def _get_logging_setup(settings: Dynaconf) -> dict:
    return {
        "version": 1,
        "disable_existing_loggers": False,
        "filters": {
            "activation_id_filter": {
                "()": "aap_eda.utils.log_tracking_id_filter.LogTrackingIdFilter",  # noqa: E501
            },
            "sensitive_data_filter": {
                "()": "aap_eda.utils.log_sanitizer.SensitiveDataFilter",
            },
        },
        "formatters": {
            "simple": {
                "format": "{asctime} {levelname:<8} {name} {message}",
                "style": "{",
            },
            "simple_with_request": {
                "format": "{asctime} {levelname:<8} [rid:{request_id}] "
                "{name} {message}",
                "style": "{",
            },
            "simple_with_tracking": {
                "format": "{asctime} {levelname:<8} [tid:{log_tracking_id}] "
                "{name} {message}",
                "style": "{",
            },
            "verbose": {
                "format": "{asctime} {levelname:<8} [rid:{request_id}] "
                "[tid:{log_tracking_id}] {name}"
                " {message}",
                "style": "{",
            },
            "ansible_rulebook": {
                "format": "{rulebook_timestamp} {levelname:<8} "
                "[tid:{log_tracking_id}] "
                "[aiid: {activation_instance_id}] {message}",
                "style": "{",
            },
        },
        "handlers": {
            "console": {
                "class": STREAM_HANDLER,
                "formatter": "simple",
                "filters": ["activation_id_filter", "sensitive_data_filter"],
            },
            "request_handler": {
                "class": STREAM_HANDLER,
                "formatter": "simple_with_request",
                "filters": ["activation_id_filter", "sensitive_data_filter"],
            },
            "tracking_handler": {
                "class": STREAM_HANDLER,
                "formatter": "simple_with_tracking",
                "filters": ["activation_id_filter", "sensitive_data_filter"],
            },
            "verbose_handler": {
                "class": STREAM_HANDLER,
                "formatter": "verbose",
                "filters": ["activation_id_filter", "sensitive_data_filter"],
            },
            "ansible_rulebook_handler": {
                "class": STREAM_HANDLER,
                "formatter": "ansible_rulebook",
                "filters": ["activation_id_filter", "sensitive_data_filter"],
            },
        },
        "root": {"handlers": ["console"], "level": "WARNING"},
        "loggers": {
            "django": {
                "handlers": ["request_handler"],
                "level": "WARNING",
                "propagate": False,
            },
            "django.request": {
                "handlers": ["console"],
                "level": settings.APP_LOG_LEVEL,
                "propagate": False,
            },
            "django.channels.server": {
                "handlers": ["console"],
                "level": settings.APP_LOG_LEVEL,
                "propagate": False,
            },
            "aap_eda": {
                "handlers": ["console"],
                "level": settings.APP_LOG_LEVEL,
                "propagate": False,
            },
            "aap_eda.api": {
                "handlers": ["request_handler"],
                "level": settings.APP_LOG_LEVEL,
                "propagate": False,
            },
            "aap_eda.wsapi.consumers": {
                "handlers": ["tracking_handler"],
                "level": settings.APP_LOG_LEVEL,
                "propagate": False,
            },
            "aap_eda.services.activation": {
                "handlers": ["verbose_handler"],
                "level": settings.APP_LOG_LEVEL,
                "propagate": False,
            },
            "aap_eda.tasks.orchestrator": {
                "handlers": ["verbose_handler"],
                "level": settings.APP_LOG_LEVEL,
                "propagate": False,
            },
            "ansible_base.jwt_consumer": {
                "handlers": ["request_handler"],
                "level": settings.APP_LOG_LEVEL,
                "propagate": False,
            },
            "ansible_base": {
                "handlers": ["console"],
                "level": settings.APP_LOG_LEVEL,
                "propagate": False,
            },
            "aap_eda.services.activation.tee_system_logger": {
                "handlers": ["ansible_rulebook_handler"],
                # controlled by activation UI, please do not alter
                "level": "DEBUG",
                "propagate": False,
            },
            "dispatcherd": {
                "handlers": ["console"],
                "level": settings.APP_LOG_LEVEL,
                "propagate": False,
            },
        },
    }


def _get_default_pg_notify_dsn_server(settings: Dynaconf) -> str:
    db_options = settings.DATABASES["default"].get("OPTIONS", {})
    return (
        f"host={settings.DATABASES['default']['HOST']} "
        f"port={settings.DATABASES['default']['PORT']} "
        f"dbname={settings.DATABASES['default']['NAME']} "
        f"user={settings.DATABASES['default']['USER']} "
        f"password={settings.DATABASES['default']['PASSWORD']} "
        f"sslmode={db_options.get('sslmode', 'allow')} "
        f"sslcert={db_options.get('sslcert', '')} "
        f"sslkey={db_options.get('sslkey', '')} "
        f"sslrootcert={db_options.get('sslrootcert', '')} "
    )


RESOURCE_SYNC_TASK = "aap_eda.tasks.shared_resources.resync_shared_resources"


def apply_resource_sync_interval(settings: Dynaconf) -> None:
    """Apply DAB RESOURCE_SYNC_INTERVAL_SECONDS; keep 900 if missing."""
    tasks = settings.get("DISPATCHERD_SCHEDULE_TASKS")
    if not tasks or RESOURCE_SYNC_TASK not in tasks:
        return
    entry = {
        "schedule": settings.get("RESOURCE_SYNC_INTERVAL_SECONDS", 900)
    }
    tasks[RESOURCE_SYNC_TASK] = entry
    # Worker settings may hold a copy after dynaconf update(); keep it in sync.
    worker = settings.get("DISPATCHERD_DEFAULT_WORKER_SETTINGS") or {}
    scheduled = (
        (worker.get("producers") or {})
        .get("ScheduledProducer", {})
        .get("task_schedule")
    )
    if scheduled is not None and RESOURCE_SYNC_TASK in scheduled:
        scheduled[RESOURCE_SYNC_TASK] = entry


def _set_resource_server(settings: Dynaconf) -> None:
    if (
        settings.RESOURCE_SERVER["URL"]
        and settings.RESOURCE_SERVER["SECRET_KEY"]
    ):
        # Interval from RESOURCE_SYNC_INTERVAL_SECONDS (DAB).
        settings.DISPATCHERD_SCHEDULE_TASKS[RESOURCE_SYNC_TASK] = {}
        apply_resource_sync_interval(settings)


def _enforce_optional_str_type(settings: Dynaconf, key: str, value) -> None:
    """Enforce Optional[str] type, converting int to str if needed."""
    if value is None:
        # None is valid for Optional[str]
        pass
    elif isinstance(value, int):
        settings[key] = str(value)
    elif isinstance(value, str):
        settings[key] = _get_stripped_str(settings, key)
    else:
        _validate_type(key, value, Optional[str])


def _enforce_str_type(settings: Dynaconf, key: str, value) -> None:
    """Enforce str type."""
    if isinstance(value, str):
        settings[key] = _get_stripped_str(settings, key)
    else:
        _validate_type(key, value, str)


def _enforce_types(settings: Dynaconf) -> None:
    for key, key_type in get_type_hints(defaults).items():
        if key_type is defaults.StrToList:
            settings[key] = _get_list_from_str(settings, key)
        elif key_type is bool:
            settings[key] = get_boolean(settings, key)
        elif key_type is int:
            settings[key] = _get_int(settings, key)
        elif key_type is defaults.UrlSlash:
            settings[key] = _get_url_end_slash(settings, key)
        elif key_type is Optional[str]:
            _enforce_optional_str_type(settings, key, settings[key])
        elif key_type is str:
            _enforce_str_type(settings, key, settings[key])
        elif not isinstance(settings[key], key_type):
            _validate_type(key, settings[key], key_type)


def _parse_k8s_resource_quantity(
    name: str, value: Optional[str]
) -> Optional[Decimal]:
    if value is None:
        return None
    if K8S_QUANTITY_RE.fullmatch(value) is None:
        raise ImproperlyConfigured(
            f"{name} setting must be a valid Kubernetes quantity."
        )
    try:
        quantity = parse_quantity(value)
    except (DecimalException, TypeError, ValueError) as exc:
        raise ImproperlyConfigured(
            f"{name} setting must be a valid Kubernetes quantity."
        ) from exc
    if not quantity.is_finite() or quantity < 0:
        raise ImproperlyConfigured(
            f"{name} setting must be a finite, non-negative "
            "Kubernetes quantity."
        )
    return quantity


def _validate_k8s_resource_requirements(settings: Dynaconf) -> None:
    """Validate Kubernetes CPU and memory requests and limits."""
    request_limit_pairs = (
        ("K8S_CPU_REQUEST", "K8S_CPU_LIMIT"),
        ("K8S_MEM_REQUEST", "K8S_MEM_LIMIT"),
    )
    for request_name, limit_name in request_limit_pairs:
        request = _parse_k8s_resource_quantity(
            request_name, settings.get(request_name)
        )
        limit = _parse_k8s_resource_quantity(
            limit_name, settings.get(limit_name)
        )
        if request is not None and limit is not None and request > limit:
            raise ImproperlyConfigured(
                f"{request_name} setting must not exceed {limit_name}."
            )


def _validate_type(key: str, value, key_type) -> None:
    """Validate that a value matches the expected type.

    Raises ImproperlyConfigured if the value does not match the type.
    """
    origin = get_origin(key_type)
    is_union = origin is Union
    if hasattr(types, "UnionType"):
        is_union = is_union or origin is types.UnionType  # noqa: E721

    if is_union:
        args = get_args(key_type)
        if not isinstance(value, args):
            type_names = " or ".join(
                t.__name__ if not isinstance(None, t) else "None" for t in args
            )
            raise ImproperlyConfigured(f"{key} setting must be a {type_names}")
    elif origin is not None:
        if not isinstance(value, origin):
            raise ImproperlyConfigured(f"{key} setting must be a {key_type}")
    elif not isinstance(value, key_type):
        raise ImproperlyConfigured(
            f"{key} setting must be a {key_type.__name__}"
        )


def apply_resource_server_auth(settings: Dynaconf) -> None:
    """Apply RESOURCE_SERVER authentication configuration.

    When deployed as part of AAP (RESOURCE_SERVER__URL is set), restrict
    authentication to JWT-only. WebsocketJWTAuthentication is retained
    because rulebook workers connect back via websocket with HS256 JWT.
    However, websocket workers (WORKER_KIND=websocket) should only use
    WebsocketJWTAuthentication, as configured in post_loading().
    """
    worker_kind = settings.get("WORKER_KIND", "api")
    if (
        settings.get("RESOURCE_SERVER__URL", None)
        and worker_kind.lower() != "websocket"
    ):
        settings.set(
            "REST_FRAMEWORK__DEFAULT_AUTHENTICATION_CLASSES",
            [
                "ansible_base.jwt_consumer.eda.auth.EDAJWTAuthentication",
                "aap_eda.api.authentication.WebsocketJWTAuthentication",
            ],
        )


def post_loading(loaded_settings: Dynaconf):
    # working on a copy first
    settings = Dynaconf()
    settings.update(loaded_settings.to_dict())

    _enforce_types(settings)
    _validate_k8s_resource_requirements(settings)

    _warn_tls_verification_disabled(settings)

    # Configure authentication classes based on worker kind
    # WebSocket workers only need WebsocketJWTAuthentication
    # for ansible-rulebook workers
    worker_kind = settings.get("WORKER_KIND", "api").lower()
    if worker_kind == "websocket":
        settings.REST_FRAMEWORK["DEFAULT_AUTHENTICATION_CLASSES"] = [
            "aap_eda.api.authentication.WebsocketJWTAuthentication",
        ]
    # Note: REST_FRAMEWORK is already configured in core.py with default values

    settings.SECRET_KEY = _get_secret_key(settings)
    settings.DATABASES = _get_databases_settings(settings)
    settings.AUTHENTICATION_BACKENDS = _config_authentication_backends()

    if settings.get("WEBSOCKET_TOKEN_BASE_URL", None) is None:
        settings.WEBSOCKET_TOKEN_BASE_URL = (
            settings.WEBSOCKET_BASE_URL.replace("ws://", "http://").replace(
                "wss://", "https://"
            )
        )
    # zero raises an exception, None takes the socket default
    if settings.get("PODMAN_SOCKET_TIMEOUT", 0) == 0:
        settings.PODMAN_SOCKET_TIMEOUT = None

    if len(set(settings.RULEBOOK_WORKER_QUEUES)) != len(
        settings.RULEBOOK_WORKER_QUEUES
    ):
        raise ImproperlyConfigured(
            "The RULEBOOK_WORKER_QUEUES setting must not contain duplicates."
        )

    # If the list is empty, use the default queue name for single node mode
    if not settings.RULEBOOK_WORKER_QUEUES:
        settings.RULEBOOK_WORKER_QUEUES = [DEFAULT_RULEBOOK_QUEUE_NAME]

    # ---------------------------------------------------------
    # APPLICATION SETTINGS
    # ---------------------------------------------------------
    settings.API_PREFIX = settings.API_PREFIX.strip("/")
    settings.SPECTACULAR_SETTINGS = _get_spectacular_settings(settings)

    # ---------------------------------------------------------
    # LOGGING SETTINGS
    # ---------------------------------------------------------
    # If DEBUG is set, keep consistent the log level
    if settings.DEBUG:
        settings.APP_LOG_LEVEL = "DEBUG"
    settings.LOGGING = _get_logging_setup(settings)

    settings.EDA_CONTROLLER_URL = settings.CONTROLLER_URL
    settings.EDA_CONTROLLER_TOKEN = settings.CONTROLLER_TOKEN
    settings.EDA_CONTROLLER_SSL_VERIFY = settings.CONTROLLER_SSL_VERIFY

    settings.RULEBOOK_LIVENESS_TIMEOUT_SECONDS = (
        settings.RULEBOOK_LIVENESS_TIMEOUT_SECONDS
        + settings.RULEBOOK_LIVENESS_CHECK_SECONDS
    )

    settings.ANSIBLE_RULEBOOK_LOG_LEVEL = get_rulebook_process_log_level(
        settings
    )

    _set_resource_server(settings)

    if not settings.PG_NOTIFY_DSN_SERVER:
        settings.PG_NOTIFY_DSN_SERVER = _get_default_pg_notify_dsn_server(
            settings
        )

    settings.API_PATH_TO_UI_PATH_MAP = settings.API_PATH_UI_PATH_MAP

    settings.DISPATCHERD_DEFAULT_SETTINGS = {
        "version": 2,
        "service": {
            "process_manager_cls": "ForkServerManager",
            "process_manager_kwargs": {
                "preload_modules": ["aap_eda.core.dispatcherd_pre_fork"],
            },
            "min_workers": settings.get(
                "DISPATCHERD_MIN_WORKERS", settings.DISPATCHERD_MIN_WORKERS
            ),
            "max_workers": settings.get(
                "DISPATCHERD_MAX_WORKERS", settings.DISPATCHERD_MAX_WORKERS
            ),
        },
        "brokers": {
            "pg_notify": {
                "config": {
                    # TODO: we might want to use a different connection
                    "conninfo": settings.PG_NOTIFY_DSN_SERVER,
                },
                "sync_connection_factory": (
                    "ansible_base.lib.utils.db."
                    "psycopg_connection_from_django"
                ),
                # Channels are only valid if this is a general worker
                "channels": [settings.DISPATCHERD_DEFAULT_CHANNEL],
                "default_publish_channel": settings.DISPATCHERD_DEFAULT_CHANNEL,  # noqa: E501
            }
        },
        "producers": {},  # producers are set by the workers
        "publish": {"default_broker": "pg_notify"},
    }

    settings.DISPATCHERD_DEFAULT_WORKER_SETTINGS = {
        **settings.DISPATCHERD_DEFAULT_SETTINGS,
        "producers": {
            "ScheduledProducer": {
                "task_schedule": settings.DISPATCHERD_SCHEDULE_TASKS,
            },
            "OnStartProducer": {
                "task_list": settings.DISPATCHERD_STARTUP_TASKS,
            },
        },
    }

    if (
        settings.RULEBOOK_QUEUE_NAME != DEFAULT_RULEBOOK_QUEUE_NAME
        and settings.RULEBOOK_QUEUE_NAME not in settings.RULEBOOK_WORKER_QUEUES
    ):
        raise ImproperlyConfigured(
            f"RULEBOOK_QUEUE_NAME '{settings.RULEBOOK_QUEUE_NAME}' "
            f"is not in RULEBOOK_WORKER_QUEUES: "
            f"{settings.RULEBOOK_WORKER_QUEUES}. "
            f"The worker's queue name must be listed in the "
            f"worker queues configuration."
        )

    if settings.get("DISPATCHERD_DEFAULT_WORKER_SETTINGS"):
        settings.RULEBOOK_QUEUE_NAME = _normalize_queue_name(
            settings.RULEBOOK_QUEUE_NAME,
        )
        settings.RULEBOOK_WORKER_QUEUES = [
            _normalize_queue_name(name)
            for name in settings.RULEBOOK_WORKER_QUEUES
        ]

    data = {
        key: settings[key]
        for key in settings
        if key not in loaded_settings or settings[key] != loaded_settings[key]
    }
    loaded_settings.update(data, loader_identifier="settings:post_loading")
