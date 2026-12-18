import base64
import json
import logging
import typing as tp
from datetime import datetime
from enum import Enum
from typing import Optional
from urllib.parse import urlparse, urlunparse

import yaml
from channels.db import database_sync_to_async
from channels.generic.websocket import AsyncWebsocketConsumer
from django.conf import settings
from django.core.exceptions import ObjectDoesNotExist
from django.db import DatabaseError
from django.utils import timezone

from aap_eda.api.vault import encrypt_string
from aap_eda.core import models
from aap_eda.core.enums import DefaultCredentialType
from aap_eda.core.exceptions import (
    DuplicateEnvKeyError,
    DuplicateFileTemplateKeyError,
    InvalidEnvKeyError,
)
from aap_eda.core.models.utils import get_default_rule_engine_credential
from aap_eda.core.utils.credentials import (
    add_default_values_to_user_inputs,
    get_resolved_secrets,
    get_secret_fields,
)
from aap_eda.core.utils.strings import extract_variables, substitute_variables
from aap_eda.middleware.request_log_middleware import assign_log_tracking_id
from aap_eda.services.auth import parse_jwt_token
from aap_eda.services.exceptions import InvalidTokenError

from .messages import (
    ActionMessage,
    AnsibleEventMessage,
    ControllerInfo,
    EndOfResponse,
    EnvVars,
    ExtraVars,
    FileContentMessage,
    HeartbeatMessage,
    JobMessage,
    Rulebook,
    VaultCollection,
    VaultPassword,
    WorkerMessage,
)

logger = logging.getLogger(__name__)

BINARY_FORMATS = {"binary_base64"}
WS_CLOSE_TOKEN_AUTH_FAILED = 4003


class MessageType(Enum):
    ACTION = "Action"
    ANSIBLE_EVENT = "AnsibleEvent"
    JOB = "Job"
    WORKER = "Worker"
    SHUTDOWN = "Shutdown"
    PROCESSED_EVENT = "ProcessedEvent"
    SESSION_STATS = "SessionStats"
    FILE_CONTENTS = "FileContents"


# Determine host status based on event type
# https://github.com/ansible/awx/blob/devel/awx/main/models/events.py#L164
class Event(Enum):
    FAILED = "runner_on_failed"
    OK = "runner_on_ok"
    ERROR = "runner_on_error"
    SKIPPED = "runner_on_skipped"
    UNREACHABLE = "runner_on_unreachable"
    NO_HOSTS = "runner_on_no_hosts"
    POLLING = "runner_on_async_poll"
    ASYNC_OK = "runner_on_async_ok"
    ASYNC_FAILURE = "runner_on_async_failed"
    RETRY = "runner_retry"
    NO_MATCHED = "playbook_on_no_hosts_matched"
    NO_REMAINING = "playbook_on_no_hosts_remaining"


host_status_map = {
    Event.FAILED: "failed",
    Event.OK: "ok",
    Event.ERROR: "failed",
    Event.SKIPPED: "skipped",
    Event.UNREACHABLE: "unreachable",
    Event.NO_HOSTS: "no remaining",
    Event.POLLING: "polling",
    Event.ASYNC_OK: "async ok",
    Event.ASYNC_FAILURE: "async failure",
    Event.RETRY: "retry",
    Event.NO_MATCHED: "no matched",
    Event.NO_REMAINING: "no remaining",
}

DATETIME_FORMAT = "%Y-%m-%dT%H:%M:%S.%f%z"


class AnsibleRulebookConsumer(AsyncWebsocketConsumer):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self._token_payload = None  # Cache parsed token payload
        self._legacy_token_warning_logged = (
            False  # Track if warning was logged
        )

    def _get_token_payload(self) -> dict:
        """Get and cache the parsed JWT token payload from websocket.

        The token is parsed once and cached for the lifetime of the
        connection. Note: The token has already been validated by
        DrfAuthMiddleware during the websocket handshake. This method
        re-parses it to access the payload.

        Returns:
            dict: The decoded JWT token payload

        Raises:
            InvalidTokenError: If token is missing or invalid
        """
        if self._token_payload is not None:
            return self._token_payload

        # Get the authorization header from the scope
        auth_value = b""
        for key, value in self.scope.get("headers", []):
            if key.lower() == b"authorization":
                auth_value = value
                break
        try:
            auth_header = auth_value.decode()
        except UnicodeDecodeError as err:
            raise InvalidTokenError(
                f"Malformed authorization header: {err}"
            ) from err

        if not auth_header:
            raise InvalidTokenError("No authorization header found")

        parts = auth_header.split()
        if len(parts) != 2 or parts[0] != "Bearer":
            raise InvalidTokenError("Invalid authorization header format")

        token = parts[1]
        payload = parse_jwt_token(token)

        # Security: Reject refresh tokens - only access tokens allowed
        token_type = payload.get("token_type")
        if token_type != "access":
            raise InvalidTokenError(
                f"Invalid token type '{token_type}' for WebSocket auth. "
                "Only access tokens are permitted."
            )

        # Cache payload only after all validations pass
        self._token_payload = payload
        return self._token_payload

    @database_sync_to_async
    def _get_activation_name(self, activation_id: str | int) -> str:
        """Get activation name safely for logging.

        Args:
            activation_id: The activation instance ID

        Returns:
            The activation name or error string
        """
        try:
            rulebook_process_instance = models.RulebookProcess.objects.get(
                id=activation_id
            )
            activation = rulebook_process_instance.get_parent()
            return activation.name
        except Exception as e:
            return f"<Error: {e}>"

    async def _validate_token_scope(
        self, activation_instance_id: str | int
    ) -> None:
        """Validate JWT token is scoped to given activation instance.

        Legacy tokens without activation_instance_id are allowed but
        generate a security warning logged once per connection.

        Args:
            activation_instance_id: The activation instance ID from the
            message

        Raises:
            InvalidTokenError: If token scope doesn't match the activation
            instance
        """
        token_dict = self._get_token_payload()

        # Check if token has activation_instance_id scope
        token_activation_id = token_dict.get("activation_instance_id")

        # If token has activation_instance_id, it must match
        if token_activation_id is not None:
            if str(token_activation_id) != str(activation_instance_id):
                logger.debug(
                    "Token scope mismatch: token=%s, message=%s",
                    token_activation_id,
                    activation_instance_id,
                )
                raise InvalidTokenError(
                    "Token scope does not match the requested "
                    "activation instance"
                )
        # Legacy token without activation_instance_id - allow but warn
        else:
            if not self._legacy_token_warning_logged:
                self._legacy_token_warning_logged = True
                activation_name = await self._get_activation_name(
                    activation_instance_id
                )
                logger.warning(
                    f"SECURITY WARNING: Legacy token without "
                    f"activation_instance_id used for activation "
                    f"'{activation_name}' (ID: {activation_instance_id}). "
                    f"RECOMMENDATION: Restart activation to generate new "
                    f"scoped token."
                )

    async def _validate_message_token_scope(self, data: dict) -> None:
        """Validate token scope for incoming message.

        Scoped tokens (with ``activation_instance_id``) require every
        message to carry ``activation_instance_id`` and the value must
        match. Legacy tokens (without ``activation_instance_id``) skip
        validation.

        ``activation_id`` and ``ansible_rulebook_id`` are legacy aliases
        for ``activation_instance_id`` that the handlers (``handle_workers``,
        ``handle_heartbeat``, ``handle_actions``, ``handle_jobs``) actually
        key their database lookups on, so when present they must agree
        with ``activation_instance_id`` - otherwise a scoped token could
        pass validation while a handler acts on a different activation.

        Args:
            data: The message data containing activation_instance_id

        Raises:
            InvalidTokenError: If token scope validation fails
        """
        token_dict = self._get_token_payload()
        token_activation_id = token_dict.get("activation_instance_id")
        if token_activation_id is None:
            return

        activation_instance_id = data.get("activation_instance_id")
        if activation_instance_id is None:
            raise InvalidTokenError(
                "Message missing activation_instance_id "
                "required by scoped token"
            )

        for alias in ("activation_id", "ansible_rulebook_id"):
            alias_value = data.get(alias)
            if alias_value is not None and str(alias_value) != str(
                activation_instance_id
            ):
                raise InvalidTokenError(
                    f"Message {alias} does not match activation_instance_id"
                )

        await self._validate_token_scope(activation_instance_id)

    async def _dispatch_message(
        self, msg_type: MessageType, data: dict
    ) -> None:
        """Dispatch message to appropriate handler based on type.

        Args:
            msg_type: The message type
            data: The message data
        """
        if msg_type == MessageType.WORKER:
            await self.handle_workers(WorkerMessage.model_validate(data))
        elif msg_type == MessageType.JOB:
            await self.handle_jobs(JobMessage.model_validate(data))
        elif msg_type == MessageType.ANSIBLE_EVENT:
            await self.handle_events(AnsibleEventMessage.model_validate(data))
        elif msg_type == MessageType.ACTION:
            await self.handle_actions(ActionMessage.model_validate(data))
        elif msg_type == MessageType.SHUTDOWN:
            logger.info("Websocket connection is closed.")
        elif msg_type == MessageType.SESSION_STATS:
            await self.handle_heartbeat(HeartbeatMessage.model_validate(data))
        else:
            logger.warning(f"Unsupported message received: {data}")

    def _log_message_error(
        self, err: Exception, msg_type: MessageType, data: dict
    ) -> None:
        """Log message processing errors with context.

        Args:
            err: The exception that occurred
            msg_type: The message type
            data: The message data
        """
        activation_id = data.get("activation_id")
        logger.error(  # NOSONAR
            f"Failed to parse message (type={msg_type.value}, "
            f"activation_id={activation_id}) "
            f"due to {type(err).__name__}: {err}"
        )

    async def receive(self, text_data=None, bytes_data=None):
        data = json.loads(text_data)

        logger.debug(f"AnsibleRulebookConsumer received: {data}")
        msg_type = MessageType(data.get("type"))

        try:
            await self._validate_message_token_scope(data)
            await self._set_log_tracking_id(data)
            await self._dispatch_message(msg_type, data)
        except (DatabaseError, ObjectDoesNotExist) as err:
            self._log_message_error(err, msg_type, data)
        except InvalidEnvKeyError as err:
            self._log_message_error(err, msg_type, data)
        except InvalidTokenError as err:
            logger.error(  # NOSONAR
                f"Token auth failed for message (type={msg_type.value}, "
                f"activation_id={data.get('activation_id')}): {err}"
            )
            await self.close(code=WS_CLOSE_TOKEN_AUTH_FAILED)

    async def handle_workers(self, message: WorkerMessage):
        additional_credentials = []
        logger.info(
            "Start to handle workers: activation_instance_id: "
            f"{message.activation_id}"
        )
        activation = await self.get_activation(message.activation_id)
        rulesets = activation.rulebook_rulesets
        extra_var = activation.extra_var

        rulebook_message = Rulebook(
            data=base64.b64encode(rulesets.encode()).decode()
        )
        if extra_var:
            extra_var_message = ExtraVars(
                data=base64.b64encode(extra_var.encode()).decode()
            )
            await self.send(text_data=extra_var_message.model_dump_json())

        await self.send(text_data=rulebook_message.model_dump_json())

        controller_info = await self.get_controller_info(activation)
        if controller_info:
            await self.send(text_data=controller_info.model_dump_json())

        rule_engine_credential = await self.get_rule_engine_credential(
            activation
        )
        if rule_engine_credential is not None:
            additional_credentials.append(rule_engine_credential)

        eda_vault_data = await self.get_eda_system_vault_passwords(activation)
        if eda_vault_data:
            vault_collection = VaultCollection(data=eda_vault_data)
            await self.send(text_data=vault_collection.model_dump_json())

        file_contents = await self.get_file_contents_from_credentials(
            activation, additional_credentials
        )
        for file_content in file_contents:
            await self.send(text_data=file_content.model_dump_json())

        env_var = await self.get_env_vars_from_credentials(
            activation, additional_credentials
        )
        if env_var:
            env_var_message = EnvVars(
                data=base64.b64encode(env_var.encode()).decode()
            )
            await self.send(text_data=env_var_message.model_dump_json())

        await self.send(text_data=EndOfResponse().model_dump_json())
        # TODO: add broadcasting later by channel groups

    async def handle_jobs(self, message: JobMessage):
        logger.info(f"Start to handle jobs: {message}")
        await self.insert_job_related_data(message)

    async def handle_events(self, message: AnsibleEventMessage):
        logger.info(f"Start to handle events: {message}")
        await self.insert_event_related_data(message)

    async def handle_actions(self, message: ActionMessage):
        logger.info(f"Start to handle actions: {message}")
        await self.insert_audit_rule_data(message)

    async def _set_log_tracking_id(self, data: dict):
        activation_instance_id = data.get("activation_id")
        if activation_instance_id:
            activation = await self.get_activation(activation_instance_id)
            assign_log_tracking_id(activation.log_tracking_id)

    @database_sync_to_async
    def handle_heartbeat(self, message: HeartbeatMessage) -> None:
        logger.info(f"Start to handle heartbeat: {message}")

        instance = models.RulebookProcess.objects.filter(
            id=message.activation_id
        ).first()

        if instance:
            instance.updated_at = message.reported_at or timezone.now()
            instance.save(update_fields=["updated_at"])

            activation = instance.get_parent()
            activation.ruleset_stats[message.stats["ruleSetName"]] = (
                message.stats
            )
            activation.save(update_fields=["ruleset_stats"])
        else:
            logger.warning(
                f"Activation instance {message.activation_id} is not present."
            )

    @database_sync_to_async
    def insert_event_related_data(self, message: AnsibleEventMessage) -> None:
        event_data = message.event or {}
        if event_data.get("stdout"):
            job_instance = models.JobInstance.objects.get(
                uuid=event_data.get("job_id")
            )

            # TODO: broadcasting
            logger.info(f"Job instance {job_instance.id} is broadcasting.")

        created = event_data.get("created")
        if created:
            created = datetime.strptime(created, "%Y-%m-%dT%H:%M:%S.%f")

        job_instance_event = models.JobInstanceEvent.objects.create(
            job_uuid=event_data.get("job_id"),
            counter=event_data.get("counter"),
            stdout=event_data.get("stdout"),
            type=event_data.get("event"),
            created_at=created,
        )
        logger.info(f"Job instance event {job_instance_event.id} is created.")

        event = event_data.get("event")
        if event and event in [item.value for item in host_status_map]:
            data = event_data.get("event_data", {})

            playbook = data.get("playbook")
            play = data.get("play")
            task = data.get("task")
            status = host_status_map[Event(event)]

            if event == "runner_on_ok" and data.get("res", {}).get("changed"):
                status = "changed"

            job_instance_host = models.JobInstanceHost.objects.create(
                job_uuid=event_data.get("job_id"),
                playbook=playbook,
                play=play,
                task=task,
                status=status,
            )
            logger.info(
                f"Job instance host {job_instance_host.id} is created."
            )

    @database_sync_to_async
    def insert_audit_rule_data(self, message: ActionMessage) -> None:
        job_instance_id = self._resolve_job_instance_id(message)

        try:
            activation_instance = models.RulebookProcess.objects.get(
                id=message.activation_id
            )
        except ObjectDoesNotExist:
            logger.error(f"RulebookProcess {message.activation_id} not found")
            raise

        audit_rule = self._get_or_create_audit_rule(
            message, activation_instance, job_instance_id
        )
        audit_action = self._get_or_create_audit_action(
            message, activation_instance, audit_rule
        )
        self._process_matching_events(message, audit_action)

    def _resolve_job_instance_id(self, message):
        if not message.job_id:
            return None
        job_instance = models.JobInstance.objects.filter(
            uuid=message.job_id
        ).first()
        return job_instance.id if job_instance else None

    def _get_or_create_audit_rule(
        self, message, activation_instance, job_instance_id
    ):
        audit_rule = models.AuditRule.objects.filter(
            rule_uuid=message.rule_uuid,
            fired_at=message.rule_run_at,
        ).first()

        if audit_rule is None:
            activation_org = models.Organization.objects.filter(
                id=activation_instance.organization.id
            ).first()
            audit_rule = models.AuditRule.objects.create(
                activation_instance_id=message.activation_id,
                name=message.rule,
                rule_uuid=message.rule_uuid,
                ruleset_uuid=message.ruleset_uuid,
                ruleset_name=message.ruleset,
                fired_at=message.rule_run_at,
                job_instance_id=job_instance_id,
                status=message.status,
                organization=activation_org,
            )
            logger.info(f"Audit rule [{audit_rule.name}] is created.")
        # if rule has multiple actions and one of its action's
        # status is 'failed', keep rule's status as 'failed'
        elif (
            audit_rule.status != message.status
            and audit_rule.status != "failed"
        ):
            audit_rule.status = message.status
            audit_rule.save()

        return audit_rule

    def _get_or_create_audit_action(
        self, message, activation_instance, audit_rule
    ):
        audit_action = models.AuditAction.objects.filter(
            id=message.action_uuid
        ).first()

        if audit_action is not None:
            return audit_action

        inputs = self._resolve_aap_inputs(activation_instance)
        url = self._get_url(message, inputs)
        audit_action = models.AuditAction.objects.create(
            id=message.action_uuid,
            fired_at=message.run_at,
            name=message.action,
            url=url,
            status=message.status,
            rule_fired_at=message.rule_run_at,
            audit_rule_id=audit_rule.id,
            status_message=message.message,
        )
        logger.info(f"Audit action [{audit_action.name}] is created.")
        return audit_action

    def _resolve_aap_inputs(self, activation_instance):
        aap_credential_type = models.CredentialType.objects.filter(
            name=DefaultCredentialType.AAP
        )
        if not aap_credential_type:
            return {}
        credentials = activation_instance.get_parent().eda_credentials.filter(
            credential_type_id=aap_credential_type[0].id
        )
        if credentials:
            return get_resolved_secrets(credentials[0])
        return {}

    def _process_matching_events(self, message, audit_action):
        for event_meta in message.matching_events.values():
            meta = event_meta.pop("meta")
            if not meta:
                continue
            audit_event = models.AuditEvent.objects.filter(
                id=meta.get("uuid")
            ).first()
            if audit_event is None:
                audit_event = models.AuditEvent.objects.create(
                    id=meta.get("uuid"),
                    source_name=meta.get("source", {}).get("name"),
                    source_type=meta.get("source", {}).get("type"),
                    payload=event_meta,
                    received_at=meta.get("received_at"),
                    rule_fired_at=message.rule_run_at,
                )
                logger.info(f"Audit event [{audit_event.id}] is created.")
            audit_event.audit_actions.add(audit_action)
            audit_event.save()

    @database_sync_to_async
    def insert_job_related_data(
        self, message: JobMessage
    ) -> models.JobInstance:
        name = message.name.strip() or f"job-{message.job_id}"
        job_instance = models.JobInstance.objects.create(
            uuid=message.job_id,
            name=name,
            action=message.action,
            ruleset=message.ruleset,
            hosts=message.hosts,
            rule=message.rule,
        )
        logger.info(f"Job instance {job_instance.id} is created.")

        activation_instance_id = message.ansible_rulebook_id
        instance = models.ActivationInstanceJobInstance.objects.create(
            job_instance_id=job_instance.id,
            activation_instance_id=activation_instance_id,
        )
        logger.info(f"ActivationInstanceJobInstance {instance.id} is created.")

        return job_instance

    @database_sync_to_async
    def get_activation(self, rulebook_process_id: str) -> models.Activation:
        try:
            rulebook_process_instance = models.RulebookProcess.objects.get(
                id=rulebook_process_id
            )
            return rulebook_process_instance.get_parent()
        except ObjectDoesNotExist:
            logger.error(f"RulebookProcess {rulebook_process_id} not found")
            raise

    @database_sync_to_async
    def get_awx_token(self, activation: models.Activation) -> tp.Optional[str]:
        """Get AWX token from the worker message."""
        if not hasattr(activation, "awx_token"):
            return None

        awx_token = activation.awx_token
        return awx_token.token.get_secret_value() if awx_token else None

    async def get_controller_info(
        self, activation: models.Activation
    ) -> tp.Optional[ControllerInfo]:
        """Get Controller Info."""
        controller_info = await self.get_controller_info_from_aap_cred(
            activation
        )
        if controller_info:
            return controller_info

        awx_token = await self.get_awx_token(activation)
        if awx_token:
            return ControllerInfo(
                url=settings.EDA_CONTROLLER_URL,
                token=awx_token,
                ssl_verify=str(settings.EDA_CONTROLLER_SSL_VERIFY),
            )
        return None

    @database_sync_to_async
    def get_controller_info_from_aap_cred(
        self, activation: models.Activation
    ) -> tp.Optional[ControllerInfo]:
        """Get AAP Credential from Activation."""
        try:
            aap_credential_type = models.CredentialType.objects.get(
                name=DefaultCredentialType.AAP
            )
            for eda_credential in activation.eda_credentials.all():
                if eda_credential.credential_type.id == aap_credential_type.id:
                    inputs = get_resolved_secrets(eda_credential)

                    return ControllerInfo(
                        url=inputs["host"],
                        token=inputs.get("oauth_token", ""),
                        ssl_verify="yes" if inputs.get("verify_ssl") else "no",
                        username=inputs.get("username", ""),
                        password=inputs.get("password", ""),
                    )
        except ObjectDoesNotExist:
            logger.warning('"AAP" credential type not found')
            return None

    @database_sync_to_async
    def get_eda_system_vault_passwords(
        self, activation: models.Activation
    ) -> tp.List[VaultPassword]:
        """Get vault info from activation."""
        vault_passwords = []

        if activation.eda_system_vault_credential:
            vault = models.EdaCredential.objects.filter(
                id=activation.eda_system_vault_credential.id
            )
        else:
            vault = models.EdaCredential.objects.none()

        vault_credential_type = models.CredentialType.objects.get(
            name=DefaultCredentialType.VAULT
        )
        for credential in activation.eda_credentials.filter(
            credential_type_id=vault_credential_type.id
        ).union(vault):
            inputs = get_resolved_secrets(credential)

            vault_passwords.append(
                VaultPassword(
                    label=inputs.get("vault_id", ""),
                    password=inputs["vault_password"],
                )
            )

        return vault_passwords

    @database_sync_to_async
    def get_rule_engine_credential(
        self, activation: models.Activation
    ) -> Optional[models.EdaCredential]:
        """Get the Rule Engine Credential."""
        if not activation.enable_persistence:
            return None
        return (
            activation.rule_engine_credential
            or get_default_rule_engine_credential()
        )

    def _get_url(self, message: ActionMessage, inputs: dict) -> str:
        if message.action not in ("run_job_template", "run_workflow_template"):
            return ""
        url = message.url

        if not message.controller_job_id:
            return url

        if not inputs:
            return url

        api_url = inputs["host"]
        urlparts = urlparse(api_url)

        path = urlparts.path.rstrip("/")
        if path == "":
            path = "/"
        if path in settings.API_PATH_TO_UI_PATH_MAP:
            path = settings.API_PATH_TO_UI_PATH_MAP[path]

        if message.action == "run_job_template":
            slug = f"{path}/jobs/playbook/{message.controller_job_id}/details/"
        else:
            slug = f"{path}/jobs/workflow/{message.controller_job_id}/details/"

        result = urlunparse(
            [
                urlparts.scheme,
                urlparts.netloc,
                slug,
                urlparts.params,
                urlparts.query,
                urlparts.fragment,
            ]
        )
        logger.info("Updated Job URL %s", result)
        return result

    @database_sync_to_async
    def get_file_contents_from_credentials(
        self,
        activation: models.Activation,
        additional_credentials: list[models.EdaCredential],
    ) -> tp.Optional[list[FileContentMessage]]:
        file_template_names = []
        file_messages = []
        for eda_credential in (
            list(activation.eda_credentials.all()) + additional_credentials
        ):
            inputs = get_resolved_secrets(eda_credential)
            injectors = eda_credential.credential_type.injectors
            binary_fields = []
            for field in eda_credential.credential_type.inputs.get(
                "fields", []
            ):
                if field.get("format") in BINARY_FORMATS:
                    binary_fields.append(field["id"])

            for template, value in injectors.get("file", {}).items():
                if template in file_template_names:
                    raise DuplicateFileTemplateKeyError(
                        f"{template} already exists"
                    )
                message = self.get_file_content_message(
                    template, binary_fields, value, inputs
                )
                if not message:
                    logger.warning(
                        f"{template} is skipped because its content is empty"
                    )
                    continue
                file_template_names.append(template)
                file_messages.append(message)
        return file_messages

    @database_sync_to_async
    def get_env_vars_from_credentials(
        self,
        activation: models.Activation,
        additional_credentials: list[models.EdaCredential],
    ) -> tp.Optional[str]:
        try:
            vault_password, vault_id = self.get_vault_password_and_id(
                activation
            )
            env_vars = {}

            for eda_credential in (
                list(activation.eda_credentials.all()) + additional_credentials
            ):
                injectors = eda_credential.credential_type.injectors
                if "env" not in injectors:
                    continue

                schema_inputs = eda_credential.credential_type.inputs
                secret_fields = get_secret_fields(schema_inputs)
                user_inputs = get_resolved_secrets(eda_credential)

                add_default_values_to_user_inputs(schema_inputs, user_inputs)

                if secret_fields:
                    self.encrypt_user_inputs(
                        secret_fields=secret_fields,
                        user_inputs=user_inputs,
                        password=vault_password,
                        vault_id=vault_id,
                    )

                self.substitute_envs(env_vars, injectors, user_inputs)

            if not env_vars:
                return None

            return yaml.dump(env_vars)
        except TypeError as err:
            raise InvalidEnvKeyError(str(err)) from err

    @staticmethod
    def encrypt_user_inputs(
        secret_fields: list[str],
        user_inputs: dict,
        password: str,
        vault_id: str,
    ) -> None:
        for key, value in user_inputs.items():
            if key in secret_fields:
                user_inputs[key] = encrypt_string(
                    password=password,
                    plaintext=value,
                    vault_id=vault_id,
                )

    @staticmethod
    def substitute_envs(
        envs: dict, injectors: dict, user_inputs: dict
    ) -> None:
        for key, value in injectors["env"].items():
            if key in envs:
                raise DuplicateEnvKeyError(f"env {key} already exists")

            envs[key] = (
                value
                if not isinstance(value, str) or "eda.filename" in value
                else substitute_variables(value, user_inputs)
            )

    @staticmethod
    def get_vault_password_and_id(
        activation: models.Activation,
    ) -> [tp.Optional[str], tp.Optional[str]]:
        if activation.eda_system_vault_credential:
            vault_inputs = get_resolved_secrets(
                activation.eda_system_vault_credential
            )
            return vault_inputs["vault_password"], vault_inputs["vault_id"]
        return None, None

    @staticmethod
    def get_file_content_message(
        template: str, binary_fields: list[str], value: str, inputs: dict
    ) -> tp.Optional[FileContentMessage]:
        binary_file = any(
            attr in binary_fields for attr in extract_variables(value)
        )

        contents = str(substitute_variables(value, inputs))
        if not contents:
            return None
        if binary_file:
            return FileContentMessage(
                template_key=template,
                data=contents,
                data_format="binary",
                eof=True,
            )
        return FileContentMessage(
            template_key=template,
            data=base64.b64encode(contents.encode()).decode(),
            eof=True,
        )
