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

import yaml
from ansible_base.lib.serializers.mixins import CleanTextMixin
from django.db.models import Q
from django.urls import reverse
from drf_spectacular.utils import extend_schema_field
from rest_framework import serializers

from aap_eda.api.serializers.credential_type import CredentialTypeRefSerializer
from aap_eda.api.serializers.fields.basic_user import BasicUserFieldSerializer
from aap_eda.api.serializers.mixins import OrganizationIdFieldMixin
from aap_eda.api.serializers.organization import OrganizationRefSerializer
from aap_eda.api.serializers.user import BasicUserSerializer
from aap_eda.core import enums, models, validators
from aap_eda.core.utils.credential_plugins import PLUGIN_TYPES
from aap_eda.core.utils.credentials import (
    get_secret_fields,
    inputs_from_store,
    inputs_to_display,
    validate_inputs,
)
from aap_eda.core.utils.crypto.base import SecretValue

LOGGER = logging.getLogger(__name__)


class EdaCredentialReferenceSerializer(serializers.Serializer):
    type = serializers.CharField(
        required=True, help_text="Type of the related resource"
    )
    id = serializers.IntegerField(
        required=True, help_text="ID of the related resource"
    )
    name = serializers.CharField(
        required=True, help_text="Name of the related resource"
    )
    uri = serializers.URLField(
        required=True, help_text="URI of the related resource"
    )


@extend_schema_field(EdaCredentialReferenceSerializer(many=True))
class EdaCredentialReferenceField(serializers.JSONField):
    pass


class EdaCredentialSerializer(serializers.ModelSerializer):
    """Serializer used during a GET."""

    inputs = serializers.SerializerMethodField()
    credential_type = CredentialTypeRefSerializer(
        required=False, allow_null=True
    )
    organization = OrganizationRefSerializer()
    references = EdaCredentialReferenceField(required=False, allow_null=True)
    created_by = BasicUserFieldSerializer()
    modified_by = BasicUserFieldSerializer()

    class Meta:
        model = models.EdaCredential
        read_only_fields = [
            "id",
            "created_at",
            "modified_at",
            "managed",
            "organization",
        ]
        fields = [
            "name",
            "description",
            "inputs",
            "credential_type",
            "references",
            "created_by",
            "modified_by",
            *read_only_fields,
        ]

    def get_inputs(self, obj) -> dict:
        return _get_inputs(obj)

    def to_representation(self, eda_credential):
        credential_type = (
            CredentialTypeRefSerializer(eda_credential.credential_type).data
            if eda_credential.credential_type
            else None
        )
        organization = (
            OrganizationRefSerializer(eda_credential.organization).data
            if eda_credential.organization
            else None
        )

        if not hasattr(self, "references"):
            self.references = None

        return {
            "id": eda_credential.id,
            "name": eda_credential.name,
            "description": eda_credential.description,
            "managed": eda_credential.managed,
            "inputs": self.get_inputs(eda_credential),
            "credential_type": credential_type,
            "organization": organization,
            "references": self.references,
            "created_at": eda_credential.created_at,
            "modified_at": eda_credential.modified_at,
            "created_by": BasicUserSerializer(eda_credential.created_by).data,
            "modified_by": BasicUserSerializer(
                eda_credential.modified_by
            ).data,
        }


class EdaCredentialCopySerializer(CleanTextMixin, serializers.ModelSerializer):
    name = serializers.CharField(
        required=True,
        validators=[validators.check_if_credential_name_used],
        help_text="Name of the new credintial",
    )

    class Meta:
        model = models.EdaCredential
        fields = [
            "name",
        ]


class _InputsGrandfatherInstance:
    """Present decrypted credential ``inputs`` as a dict for CleanTextMixin.

    ``EdaCredential.inputs`` is stored in an ``EncryptedTextField``
    (YAML blob).
    ``CleanTextMixin`` JSON grandfathering expects ``instance.inputs`` to be a
    dict like Controller's ``CredentialInputField``; this proxy supplies the
    decoded map without mutating the model.
    """

    __slots__ = ("_instance", "_inputs_dict")

    def __init__(self, instance, inputs_dict):
        self._instance = instance
        self._inputs_dict = inputs_dict

    def __getattr__(self, name):
        if name == "inputs":
            return self._inputs_dict
        return getattr(self._instance, name)


class _EncryptedInputsClassifyMixin:
    """Reclassify ``inputs`` from text_fields to json_fields.

    ``EncryptedTextField.get_internal_type()`` returns ``"TextField"``, so
    ``CleanTextMixin._classify_fields`` puts ``inputs`` into text_fields.
    Because the serializer declares ``inputs = serializers.JSONField()``,
    the submitted value is a *dict*, which ``_validate_text_fields`` silently
    skips (``not isinstance(value, str)``).  Moving it to json_fields lets
    ``_validate_json_fields`` recurse into nested keys and honour
    ``excluded_json_keys`` for secret sub-keys.
    """

    def _classify_fields(self, model):
        text_fields, json_fields = super()._classify_fields(model)
        if "inputs" in text_fields:
            text_fields = [f for f in text_fields if f != "inputs"]
            json_fields = [*json_fields, "inputs"]
        return text_fields, json_fields

    def _stored_inputs_dict_for_clean_text(self):
        """Return decoded credential inputs for CleanText grandfathering."""
        if not self.instance:
            return None
        try:
            raw = self.instance.inputs
            if isinstance(raw, SecretValue):
                raw = raw.get_secret_value()
            if not isinstance(raw, str) or not raw.strip():
                return {}
            decoded = inputs_from_store(raw)
            if decoded is None:
                return {}
            if not isinstance(decoded, dict):
                LOGGER.warning(
                    "Credential inputs YAML did not decode to a dict; "
                    "skipping inputs grandfathering"
                )
                return None
            return decoded
        except (AttributeError, ValueError, TypeError, yaml.YAMLError) as exc:
            LOGGER.warning(
                "Failed to decode credential inputs for CleanTextMixin "
                "(%s); skipping inputs grandfathering",
                type(exc).__name__,
            )
            return None

    def _validate_json_field(self, field_name, value):
        if field_name != "inputs" or not self.instance:
            return super()._validate_json_field(field_name, value)

        stored_dict = self._stored_inputs_dict_for_clean_text()
        if not isinstance(stored_dict, dict):
            return super()._validate_json_field(field_name, value)

        instance = self.instance
        self.instance = _InputsGrandfatherInstance(instance, stored_dict)
        try:
            return super()._validate_json_field(field_name, value)
        finally:
            self.instance = instance


class EdaCredentialCreateSerializer(
    _EncryptedInputsClassifyMixin,
    CleanTextMixin,
    OrganizationIdFieldMixin,
    serializers.ModelSerializer,
):
    """Create an EDA credential."""

    credential_type_id = serializers.IntegerField(
        required=True,
        allow_null=False,
        validators=[validators.check_if_credential_type_exists],
        error_messages={
            "null": "Credential Type is needed",
            "required": "Credential Type is required",
        },
    )
    inputs = serializers.JSONField()

    def validate(self, data):
        credential_type = models.CredentialType.objects.get(
            id=data.get("credential_type_id")
        )

        # Only secret sub-keys inside `inputs` are excluded from
        # CleanTextMixin free-text checks; non-secret sub-keys
        # (e.g. host, username) are validated normally.
        secret_keys = get_secret_fields(credential_type.inputs)
        self.excluded_json_keys = {
            "inputs": frozenset(secret_keys),
        }

        # Analytics only allows one credential
        if (
            credential_type.name in enums.SINGLETON_CREDENTIAL_TYPES
            and models.EdaCredential.objects.filter(
                credential_type=credential_type
            ).exists()
        ):
            raise serializers.ValidationError(
                "Only one credential is allowed for type: "
                f"{credential_type.name}"
            )

        inputs = data.get("inputs", {})
        old_inputs = {}
        request = self.context.get("request")
        if request and "/copy/" in request.path:
            old_inputs = inputs

        # Skip validation for fields with external SMS placeholders
        # (fields that will be populated by CredentialInputSource at runtime)
        # Placeholder format: "Value is managed by {plugin_type}: ..."
        skip_fields = {
            field_name
            for field_name, field_value in inputs.items()
            if isinstance(field_value, str)
            and field_value.startswith("Value is managed by")
            and any(
                f"Value is managed by {plugin}:" in field_value
                for plugin in PLUGIN_TYPES.keys()
            )
        }

        errors = validate_inputs(
            credential_type,
            credential_type.inputs,
            inputs,
            "fields",
            old_inputs,
            skip_fields,
        )
        if bool(errors):
            raise serializers.ValidationError(errors)

        return super().validate(data)

    class Meta:
        model = models.EdaCredential
        fields = [
            "name",
            "description",
            "inputs",
            "credential_type_id",
            "organization_id",
        ]


class EdaCredentialUpdateSerializer(
    _EncryptedInputsClassifyMixin,
    CleanTextMixin,
    OrganizationIdFieldMixin,
    serializers.ModelSerializer,
):
    """Update an EDA credential."""

    inputs = serializers.JSONField()

    def validate(self, data):
        credential_type = self.instance.credential_type

        # Only secret sub-keys inside `inputs` are excluded from
        # CleanTextMixin free-text checks; non-secret sub-keys
        # (e.g. host, username) are validated normally.
        secret_keys = get_secret_fields(credential_type.inputs)
        self.excluded_json_keys = {
            "inputs": frozenset(secret_keys),
        }

        try:
            old_inputs = inputs_from_store(
                self.instance.inputs.get_secret_value()
            )
        except (AttributeError, ValueError) as e:
            LOGGER.warning(f"Failed to load existing inputs: {e}")
            old_inputs = {}

        inputs = data.get("inputs", {})
        # allow empty inputs during updating
        if self.partial and not bool(inputs):
            return super().validate(data)

        # Skip validation for fields with external SMS placeholder values
        # (populated by CredentialInputSource at runtime). This includes:
        # 1. Fields already linked to input sources with placeholder values
        # 2. Fields being updated to placeholder values (before input source
        #    creation)
        def is_external_sms_placeholder(value):
            return (
                isinstance(value, str)
                and value.startswith("Value is managed by")
                and any(
                    f"Value is managed by {plugin}:" in value
                    for plugin in PLUGIN_TYPES.keys()
                )
            )

        # Collect field names from existing input sources with placeholders
        skip_fields = {
            obj.input_field_name
            for obj in self.instance.input_sources.all()
            if is_external_sms_placeholder(inputs.get(obj.input_field_name))
        }

        # Also include fields being updated to placeholder values
        # (even if no input source exists yet)
        skip_fields.update(
            field_name
            for field_name, field_value in inputs.items()
            if is_external_sms_placeholder(field_value)
        )

        errors = validate_inputs(
            credential_type,
            credential_type.inputs,
            inputs,
            "fields",
            old_inputs,
            skip_fields,
        )
        if bool(errors):
            raise serializers.ValidationError(errors)

        return super().validate(data)

    class Meta:
        model = models.EdaCredential
        fields = [
            "name",
            "description",
            "inputs",
            "organization_id",
        ]


class EdaCredentialRefSerializer(serializers.ModelSerializer):
    """Serializer for EdaCredential reference."""

    inputs = serializers.SerializerMethodField()

    class Meta:
        model = models.EdaCredential
        fields = [
            "id",
            "name",
            "description",
            "inputs",
            "managed",
            "credential_type_id",
            "organization_id",
        ]
        read_only_fields = ["id"]

    def get_inputs(self, obj) -> dict:
        return _get_inputs(obj)


def _get_inputs(obj) -> dict:
    inputs = (
        obj.inputs.get_secret_value()
        if isinstance(obj.inputs, SecretValue)
        else obj.inputs
    )
    return inputs_to_display(
        obj.credential_type.inputs,
        inputs,
    )


def get_references(eda_credential: models.EdaCredential) -> list[dict]:
    resources = []

    used_activations = eda_credential.activations.all()
    used_decision_environments = models.DecisionEnvironment.objects.filter(
        eda_credential=eda_credential
    )
    used_projects = models.Project.objects.filter(
        Q(eda_credential=eda_credential)
        | Q(signature_validation_credential=eda_credential)
    )
    used_event_streams = models.EventStream.objects.filter(
        eda_credential=eda_credential
    )

    for activation in used_activations:
        resource = {
            "type": "Activation",
            "id": activation.id,
            "name": activation.name,
            "uri": reverse("activation-detail", kwargs={"pk": activation.id}),
        }
        resources.append(resource)

    for decision_environment in used_decision_environments:
        resource = {
            "type": "DecisionEnvironment",
            "id": decision_environment.id,
            "name": decision_environment.name,
            "uri": reverse(
                "decisionenvironment-detail",
                kwargs={"pk": decision_environment.id},
            ),
        }
        resources.append(resource)

    for project in used_projects:
        resource = {
            "type": "Project",
            "id": project.id,
            "name": project.name,
            "uri": reverse("project-detail", kwargs={"pk": project.id}),
        }
        resources.append(resource)

    for event_stream in used_event_streams:
        resource = {
            "type": "EventStream",
            "id": event_stream.id,
            "name": event_stream.name,
            "uri": reverse(
                "eventstream-detail", kwargs={"pk": event_stream.id}
            ),
        }
        resources.append(resource)

    return resources


class EdaCredentialTestSerializer(serializers.ModelSerializer):
    """Serializer for the Credential Test."""

    metadata = serializers.JSONField(
        required=False,
        help_text="Metadata of the credential for testing",
    )

    def validate(self, attrs):
        metadata = attrs.get("metadata", {})
        inputs = inputs_from_store(self.instance.inputs.get_secret_value())

        validators.check_credential_test_data(
            self.instance.credential_type, inputs, metadata
        )
        attrs["inputs"] = inputs
        return attrs

    class Meta:
        model = models.EdaCredential
        fields = [
            "metadata",
        ]
