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

import base64
import hashlib
import re
import secrets
import tempfile
import typing
from datetime import datetime, timezone
from typing import Any, Optional

import gnupg
import jinja2
import validators
import yaml
from cryptography import x509
from cryptography.exceptions import UnsupportedAlgorithm
from cryptography.x509.oid import NameOID
from django.core.exceptions import ValidationError
from django.forms import model_to_dict
from django.utils.translation import gettext_lazy as _
from rest_framework import serializers

from aap_eda.api.constants import EDA_SERVER_VAULT_LABEL
from aap_eda.core import enums
from aap_eda.core.utils.credential_plugins import PLUGIN_TYPES
from aap_eda.core.utils.crypto.base import SecretValue
from aap_eda.core.utils.external_sms import get_external_secrets
from aap_eda.core.utils.strings import _SANDBOXED_ENV

if typing.TYPE_CHECKING:
    from aap_eda.core import models

import logging

from aap_eda.core.utils.awx import validate_ssh_private_key

LOGGER = logging.getLogger(__name__)
ENCRYPTED_STRING = "$encrypted$"
EDA_PREFIX = "EDA_"
SUPPORTED_KEYS_IN_INJECTORS = {"env", "extra_vars", "file"}
PROTECTED_PASSPHRASE_ERROR = (
    "The key is passphrase protected, please provide passphrase."
)
EXTERNAL_SMS_PLACEHOLDER_PREFIX = "Value is managed by"
AES_SALT_ERROR = (
    "When using format aes_key you need another field "
    "with format aes_salt to store the salt"
)

RESERVED_EXTRA_VAR_KEYS = {"ansible", "eda"}
VALID_FIELD_FORMATS = {
    "aes_key",
    "aes_salt",
    "binary_base64",
    "pem_certificate",
    "ssh_private_key",
    "url",
    "vault_id",
}
OWASP_ITERATION_RECOMMENDATION = 600000
MINIMUM_AES_SECRET_LEN = 12


class InjectorMissingKeyException(Exception):
    pass


class InjectorInvalidTemplateKey(Exception):
    pass


class InjectorDuplicateKey(Exception):
    pass


def inputs_to_display(
    schema: dict, inputs: str, section: str = "fields"
) -> dict:
    secret_fields = get_secret_fields(schema, section)
    decoded_inputs = inputs_from_store(inputs)
    result = {}

    for key in decoded_inputs.keys():
        if key in secret_fields:
            if decoded_inputs[key]:
                result[key] = ENCRYPTED_STRING
        else:
            result[key] = decoded_inputs[key]

    return result


def get_secret_fields(schema: dict, section: str = "fields") -> list[str]:
    return [
        field["id"]
        for field in schema.get(section, [])
        if "secret" in field and bool(field["secret"])
    ]


def inputs_to_store(inputs: dict, old_inputs_str: str = None) -> str:
    return yaml.dump(inputs_to_store_dict(inputs, old_inputs_str))


def inputs_to_store_dict(inputs: dict, old_inputs_str: str = None) -> dict:
    old_inputs = (
        inputs_from_store(old_inputs_str.get_secret_value())
        if old_inputs_str
        else {}
    )

    old_inputs.update(
        (k, inputs[k]) for k, v in inputs.items() if v != ENCRYPTED_STRING
    )
    return old_inputs


def inputs_from_store(inputs: str) -> dict:
    return yaml.safe_load(inputs)


def is_external_sms_placeholder(value: Any) -> bool:
    """Check whether a value is an external SMS placeholder.

    Placeholder format: "Value is managed by {plugin_type}: ...". Only
    values naming a plugin type registered in PLUGIN_TYPES are
    recognized. Fields holding one of these placeholders are populated
    by CredentialInputSource at runtime and should be excluded from
    content validation via the `skip_fields` argument of
    `validate_inputs`.
    """
    return (
        isinstance(value, str)
        and value.startswith(EXTERNAL_SMS_PLACEHOLDER_PREFIX)
        and any(
            f"{EXTERNAL_SMS_PLACEHOLDER_PREFIX} {plugin}:" in value
            for plugin in PLUGIN_TYPES.keys()
        )
    )


def get_external_sms_skip_fields(inputs: dict) -> set[str]:
    """Return the names of fields holding an external SMS placeholder.

    These are the fields that should be passed as `skip_fields` to
    `validate_inputs`, since their real values are populated by
    CredentialInputSource at runtime and the placeholder currently
    stored in `inputs` should not be validated as real content.
    """
    return {
        field_name
        for field_name, field_value in inputs.items()
        if is_external_sms_placeholder(field_value)
    }


def validate_inputs(
    credential_type: "models.CredentialType",
    schema: dict,
    inputs: dict,
    section: str = "fields",
    old_inputs: Optional[dict] = None,
    skip_fields: Optional[set[str]] = None,
) -> dict:
    """Validate user inputs against credential schema.

    Args:
        credential_type: The credential type being validated
        schema: The credential schema
        inputs: User input values to validate
        section: Section to validate - "fields" or "metadata"
        old_inputs: Previous input values for comparison (used in updates)
        skip_fields: Set of field names to skip validation for
            (e.g., fields populated by external SMS)

    Sample output:
    {
        "password": ["Cannot be blank"]
        "verify_ssl": ["Must be a boolean"]
        "region": ["Must be one of the choices"]
    }

    Return an empty dict if no error.
    """
    if old_inputs is None:
        old_inputs = {}
    if skip_fields is None:
        skip_fields = set()

    errors = {}
    section_keys, section_fields, required_fields = _resolve_section(
        schema, section
    )

    invalid_keys = inputs.keys() - section_keys
    if bool(invalid_keys):
        errors["inputs"] = (
            f"Input keys {invalid_keys} are not defined "
            f"in the schema. Allowed keys are: {section_keys}"
        )

        return errors

    aes_salt, aes_salt_field = _compute_aes_salt(schema, old_inputs)

    for data in section_fields:
        _validate_field(
            data,
            inputs,
            required_fields,
            errors,
            credential_type,
            schema,
            skip_fields,
        )

    # AES salt/key bookkeeping is infrastructure housekeeping, not user
    # input validation: the salt must be (re)populated and AES keys
    # (re)derived for every matching field on every save, regardless of
    # which validation branch above ran (or didn't run) for that field
    # -- including fields with no user-supplied value and fields in
    # skip_fields. It's deliberately a separate, unconditional pass so
    # it can never be skipped by a `return` added to `_validate_field`.
    _apply_aes_bookkeeping(
        section_fields, inputs, errors, old_inputs, aes_salt, aes_salt_field
    )

    return errors


def _resolve_section(
    schema: dict, section: str
) -> tuple[set[str], list[dict], set[str]]:
    """Resolve the keys, fields and required fields for a section.

    The section is either "fields" or "metadata".
    """
    schema_fields = schema.get("fields", [])
    schema_keys = {field["id"] for field in schema_fields}

    metadata_fields = schema.get("metadata", [])
    metadata_keys = {field["id"] for field in metadata_fields}

    required_fields = set(schema.get("required", []))

    if section == "fields":
        return schema_keys, schema_fields, required_fields - metadata_keys
    return metadata_keys, metadata_fields, required_fields - schema_keys


def _compute_aes_salt(
    schema: dict, old_inputs: dict
) -> tuple[Optional[str], Optional[str]]:
    """Return the (salt value, salt field name) for a credential schema.

    The salt is auto-generated on credential creation and reused on
    update (read from old_inputs) once it exists. Returns (None, None)
    when the schema has no aes_salt field.
    """
    aes_salt_field = _get_aes_salt_field(schema)
    if not aes_salt_field:
        return None, None

    if old_inputs and aes_salt_field in old_inputs:
        return old_inputs[aes_salt_field], aes_salt_field
    return secrets.token_hex(32), aes_salt_field


def _apply_aes_bookkeeping(
    section_fields: list[dict],
    inputs: dict,
    errors: dict,
    old_inputs: dict,
    aes_salt: Optional[str],
    aes_salt_field: Optional[str],
) -> None:
    """Run AES salt/key bookkeeping for every field in the schema."""
    if not aes_salt_field:
        return

    for data in section_fields:
        field = data["id"]
        _apply_aes_fields(
            data,
            field,
            inputs,
            errors,
            f"inputs.{field}",
            old_inputs,
            aes_salt,
        )


def _validate_field_type_and_value(
    field, user_input, errors, display_field, required
):
    """Validate field type and handle required/empty checks."""
    if user_input is None:
        return False
    if not isinstance(user_input, (str, bool)):
        msg = (
            "Input fields must have a boolean or string "
            f"value. The value provided in the '{field}' "
            f"field is of type "
            f"{type(user_input).__name__}."
        )
        errors[display_field] = [msg]
        return True
    if (
        required
        and isinstance(user_input, str)
        and len(user_input.strip()) == 0
    ):
        errors[display_field] = ["Cannot be blank"]
        return True
    return False


def _validate_field(
    data,
    inputs,
    required_fields,
    errors,
    credential_type,
    schema,
    skip_fields=None,
):
    """Validate a single field's content against the schema.

    This only validates/normalizes user-supplied content (required,
    type, format, boolean, choices). AES salt/key bookkeeping is
    handled separately and unconditionally in `validate_inputs`, so it
    is unaffected by the early returns below.

    Args:
        skip_fields: Set of field names to skip validation for
            (e.g., fields populated by external SMS)
    """
    if skip_fields is None:
        skip_fields = set()

    field = data["id"]
    if field in skip_fields:
        return

    required = field in required_fields
    default = data.get("default")
    user_input = inputs.get(field)
    display_field = f"inputs.{field}"

    if user_input is None:
        if default:
            inputs[field] = default
        if required and not default:
            errors[display_field] = ["Cannot be blank"]
        return

    if _validate_field_type_and_value(
        field, user_input, errors, display_field, required
    ):
        return

    _validate_field_format(
        data,
        field,
        user_input,
        inputs,
        errors,
        display_field,
        credential_type,
        schema,
    )

    if data.get("type") == "boolean":
        if user_input and not isinstance(user_input, bool):
            errors[display_field] = ["Must be a boolean"]
        return

    choices = data.get("choices")
    if choices and user_input and user_input not in choices:
        errors[display_field] = [f"Must be one of the choices: {choices}"]


def _apply_aes_fields(
    data, field, inputs, errors, display_field, old_inputs, aes_salt
):
    """Apply AES salt and key field processing."""
    if data.get("format") == "aes_salt" and aes_salt is not None:
        inputs[field] = aes_salt

    value = inputs.get(field)
    if data.get("format") == "aes_key" and value:
        if not isinstance(value, str):
            # Field already failed type validation (see
            # _validate_field_type_and_value) and has a recorded
            # error; don't attempt to derive a key from a non-string
            # value, which would raise instead of returning errors.
            return
        if aes_salt is None:
            errors[display_field] = [AES_SALT_ERROR]
        # If this is update preserve the old values
        elif old_inputs.get(field) != value:
            inputs[field] = _get_aes_key(value, aes_salt)


def _validate_field_format(
    data,
    field,
    user_input,
    inputs,
    errors,
    display_field,
    credential_type,
    schema,
):
    """Run format and type-specific validations."""
    _check_format_errors(
        data, user_input, inputs, errors, display_field, schema
    )

    # We apply particular requirements on "host" when it
    # is associated with a container registry.
    if (
        credential_type.name == enums.DefaultCredentialType.REGISTRY
        and field == "host"
        and user_input
    ):
        result = _validate_registry_host_name(user_input)
        if bool(result):
            errors[display_field] = result

    if field == "gpg_public_key":
        result = _validate_gpg_public_key(user_input)
        if bool(result):
            errors[display_field] = result

    # Special validation for mTLS certificate and subject
    if (
        credential_type.name == enums.EventStreamCredentialType.MTLS
        and field == "subject"
        and user_input
    ):
        subject_errors = _validate_certificate_subject_format(user_input)
        if bool(subject_errors):
            errors["inputs.subject"] = subject_errors


def _check_format_errors(
    data, user_input, inputs, errors, display_field, schema
):
    """Check format-specific validation errors."""
    if not (data.get("format") and user_input):
        return
    result = _validate_format(
        schema=schema,
        data_type=data.get("format"),
        data=user_input,
        inputs=inputs,
    )
    if not bool(result):
        return
    if PROTECTED_PASSPHRASE_ERROR in result:
        errors["inputs.ssh_key_unlock"] = result
    else:
        errors[display_field] = result


def validate_schema(schema: dict) -> list[str]:
    """Validate a credential schema.

    Return an empty list if no errors.
    """
    errors = []
    if not isinstance(schema, dict):
        errors.append("schema must be in dict format")
        return errors

    fields = schema.get("fields")
    if not fields:
        return errors

    if not isinstance(fields, list):
        errors.append("'fields' must be a list")
        return errors

    id_fields = _get_id_fields(schema)
    metadata_fields = _get_id_fields(schema, "metadata")
    _validate_field_ids(id_fields, errors)
    formats_found = _validate_schema_fields(fields, errors)

    if "aes_key" in formats_found and "aes_salt" not in formats_found:
        errors.append(AES_SALT_ERROR)

    _validate_required_fields(schema, id_fields, metadata_fields, errors)
    return errors


def _validate_field_ids(id_fields, errors):
    """Check for duplicate and invalid field IDs."""
    seen = set()
    duplicates = set()
    for field_id in id_fields:
        if field_id in seen:
            duplicates.add(field_id)
        seen.add(field_id)

    if duplicates:
        errors.append(f"Duplicate fields: {duplicates} found")

    for field_id in id_fields:
        if field_id.upper().startswith(EDA_PREFIX):
            errors.append(f"{field_id} should not start with {EDA_PREFIX}")
        if not bool(re.match(r"^\w+$", field_id)):
            errors.append(
                f"{field_id} can only contain alphanumeric "
                "and underscore characters"
            )


def _validate_schema_fields(fields, errors):
    """Validate individual field definitions in a schema."""
    formats_found = []
    for field in fields:
        _validate_single_schema_field(field, errors, formats_found)
    return formats_found


def _validate_single_schema_field(field, errors, formats_found):
    """Validate a single field definition."""
    for option in ["id", "label"]:
        value = field.get(option)
        if not value or not isinstance(value, str):
            errors.append(f"{option} must exist and be a string")

    field_type = field.get("type")
    if field_type and field_type not in ["string", "boolean"]:
        errors.append("type must be either string or boolean")

    choices = field.get("choices")
    if choices and (
        not isinstance(choices, list)
        or any(not isinstance(choice, str) for choice in choices)
    ):
        errors.append("choices must be a list of strings")

    for option, expected_type in [
        ("secret", bool),
        ("multiline", bool),
        ("help_text", str),
        ("format", str),
    ]:
        value = field.get(option)
        type_name = "a boolean" if expected_type is bool else "a string"
        if value is not None and not isinstance(value, expected_type):
            errors.append(f"{option} must be {type_name}")

    _validate_field_default(field, errors)
    _validate_field_format_definition(field, errors, formats_found)


def _validate_field_default(field, errors):
    default_value = field.get("default")
    if default_value is not None and not isinstance(
        default_value, (str, bool)
    ):
        errors.append(
            f"default for field '{field.get('id')}' "
            "must be a string or boolean"
        )


def _validate_field_format_definition(field, errors, formats_found):
    field_format = field.get("format")
    # Only validate format if it's a string
    # (non-string types are caught by the validation above)
    if not field_format or not isinstance(field_format, str):
        return
    formats_found.append(field_format)
    if field_format not in VALID_FIELD_FORMATS:
        errors.append(
            f"invalid format: {field_format} "
            f"for field {field.get('id')} "
            "must be one of "
            f"{' '.join(sorted(VALID_FIELD_FORMATS))}"
        )


def _validate_required_fields(schema, id_fields, metadata_fields, errors):
    """Validate the required fields list."""
    required_fields = schema.get("required")
    if not required_fields:
        return
    if not isinstance(required_fields, list):
        errors.append("required must be a list of strings")
        return
    for field_id in required_fields:
        if field_id not in id_fields and field_id not in metadata_fields:
            errors.append(f"required field {field_id} does not exist")


def validate_injectors(schema: dict, injectors: dict) -> dict:
    errors = []

    if not isinstance(injectors, dict):
        errors.append("Injectors must be in Key-Value pairs format")

    injector_keys = set(injectors.keys())
    if not injector_keys.issubset(SUPPORTED_KEYS_IN_INJECTORS):
        errors.append(
            "Injectors must have keys defined in"
            f" {sorted(SUPPORTED_KEYS_IN_INJECTORS)}"
        )

    context = _default_context(schema, injectors)
    key_names = []
    for field in SUPPORTED_KEYS_IN_INJECTORS:
        _validate_injector_field(field, injectors, context, key_names, errors)

    return {"injectors": errors} if bool(errors) else {}


def _validate_injector_field(field, injectors, context, key_names, errors):
    """Validate a single injector field."""
    input_data = injectors.get(field)
    if not input_data:
        return

    if not isinstance(input_data, dict):
        errors.append(f"{field} must be a dict type")
        return

    try:
        if field in ["extra_vars", "env"]:
            check_reserved_keys_in_extra_vars(input_data)
    except ValidationError as e:
        errors.append(e.message)
        return

    for k, v in input_data.items():
        try:
            if k in key_names:
                raise InjectorDuplicateKey(
                    f"Injector {field} key: {k} already exists"
                )
            if field == "file":
                _validate_file_template_key(k, key_names)
            if isinstance(v, str):
                _check_jinja_string(v, context)
            key_names.append(k)
        except InjectorMissingKeyException as e:
            errors.append(
                f"Injector key: {k} has a value which "
                f"refers to an undefined key error: {e}"
            )
        except (
            InjectorInvalidTemplateKey,
            InjectorDuplicateKey,
        ) as e:
            errors.append(f"{e}")


def validate_registry_host_name(host: str) -> None:
    errors = _validate_registry_host_name(host)
    if bool(errors):
        raise serializers.ValidationError(f"invalid host name: {host}")


def _validate_registry_host_name(host: str) -> list[str]:
    errors = []

    # Yes, validators returns (not throws) an exception if the argument doesn't
    # pass muster (it returns True otherwise).  Consequently we have to check
    # the class of the return to know what happened and if it's not validators'
    # validation exception raise whatever the heck it is.
    validity = validators.hostname(host)
    if isinstance(validity, Exception):
        if not isinstance(validity, validators.ValidationError):
            raise validity
        errors.append("Host format invalid")
    return errors


def field_exists(schema: dict, name: str, section: str = "fields") -> bool:
    for field in schema.get(section, []):
        if field.get("id") == name:
            return True
    return False


def _get_id_fields(schema: dict, section: str = "fields") -> list[str]:
    fields = schema.get(section, [])

    return [field.get("id") for field in fields if field.get("id")]


def _default_context(schema: dict, injectors: dict) -> dict:
    context = {}

    fields = schema.get("fields", [])

    for field in fields:
        field_type = field.get("type")
        if field_type == "boolean":
            context[field["id"]] = True
        else:
            context[field["id"]] = ""

        default = field.get("default")
        if default:
            context[field["id"]] = default

        choices = field.get("choices")
        if choices and isinstance(choices, list):
            context[field["id"]] = choices[0]

    _add_file_template_keys(context, injectors.get("file", {}))
    return context


def _check_jinja_string(value: str, context: dict) -> str:
    try:
        if "{{" in value and "}}" in value:
            result = _SANDBOXED_ENV.from_string(value).render(context)
            if isinstance(result, jinja2.runtime.StrictUndefined):
                raise InjectorMissingKeyException(f"{value} is undefined")
    except jinja2.exceptions.UndefinedError:
        raise InjectorMissingKeyException(f"{value} is undefined")
    except jinja2.exceptions.SecurityError as e:
        raise InjectorInvalidTemplateKey(str(e))


def _validate_format(
    schema: dict, data_type: str, data: str, inputs: dict
) -> list[str]:
    errors = []
    if data_type == "vault_id":
        return _validate_vault_id(data)

    elif data_type == "ssh_private_key":
        return _validate_ssh_key(schema, data, inputs)

    elif data_type == "pem_certificate":
        return _validate_pem_certificate(data)

    elif data_type == "aes_key":
        return _validate_aes_key(schema, data)

    return errors


def _validate_vault_id(data: str) -> list[str]:
    errors = []

    if not bool(re.match(r"^\w+$", data)):
        errors.append(
            "vault_id can only contain alphanumeric and "
            "underscore characters"
        )

    if data == EDA_SERVER_VAULT_LABEL:
        errors.append(f"vault_id can not be {EDA_SERVER_VAULT_LABEL}")

    return errors


def _validate_ssh_key(schema: dict, data: str, inputs: dict) -> list[str]:
    errors = []
    try:
        results = validate_ssh_private_key(data)

        if results[0]["type"] != "PRIVATE KEY":
            errors.append("Data is not a private key")

        id_fields = _get_id_fields(schema)

        if "ssh_key_unlock" in id_fields and "ssh_key_data" in id_fields:
            if results[0]["key_enc"] and not inputs.get("ssh_key_unlock"):
                errors.append(PROTECTED_PASSPHRASE_ERROR)
    except ValidationError as e:
        errors.append(str(e))

    return errors


def _validate_gpg_public_key(key_data: str) -> list[str]:
    errors = []

    with tempfile.TemporaryDirectory() as temp_dir:
        try:
            gpg = gnupg.GPG(gnupghome=temp_dir)
            import_result = gpg.import_keys(key_data)
            error = import_result.stderr

            if import_result.returncode != 0:
                errors.append(f"No valid GPG data found: {error}")
                return errors

            if import_result.sec_read > 0:
                errors.append(f"Key is not a public key: {error}")
        except Exception as e:
            msg = f"Failed to validate GPG key: {str(e)}"
            errors.append(msg)

    return errors


def _validate_file_template_key(key: str, key_names: list[str]) -> None:
    keys = key.split(".")
    if keys[0] != "template":
        raise InjectorInvalidTemplateKey(
            _(
                "Injector %(injector_type)s key: %(key)s "
                "should start with template"
            )
            % {"injector_type": "file", "key": key}
        )
    if len(keys) > 2:
        raise InjectorInvalidTemplateKey(
            _(
                "Injector %(injector_type)s key: %(key)s "
                "cannot contain multiple dots"
            )
            % {"injector_type": "file", "key": key}
        )

    if len(keys) == 1:
        for known_key in key_names:
            if known_key.startswith("template"):
                raise InjectorInvalidTemplateKey(
                    _(
                        "Injector %(injector_type)s key: %(key)s "
                        "cannot be mixed with fully qualified keys"
                    )
                    % {"injector_type": "file", "key": key}
                )
    if len(keys) == 2:
        for known_key in key_names:
            if known_key == "template":
                raise InjectorInvalidTemplateKey(
                    _(
                        "Injector %(injector_type)s key: %(key)s "
                        "cannot be mixed with template key"
                    )
                    % {"injector_type": "file", "key": key}
                )


def check_reserved_keys_in_extra_vars(data: dict[str, Any]) -> None:
    for key in data.keys():
        if key in RESERVED_EXTRA_VAR_KEYS:
            raise ValidationError(
                _(
                    "Extra vars key '%(key)s' cannot be one of these "
                    "reserved keys '%(reserved)s'"
                )
                % {
                    "key": key,
                    "reserved": ", ".join(sorted((RESERVED_EXTRA_VAR_KEYS))),
                }
            )


def _validate_pem_certificate(cert_data: str) -> list[str]:
    """Validate PEM certificate format and content.

    Args:
        cert_data: Certificate data in PEM format

    Returns:
        List of error messages, empty if valid
    """
    errors = []

    if not cert_data or not cert_data.strip():
        errors.append("Certificate data cannot be empty")
        return errors

    certs = []
    try:
        # Try to load as single certificate first
        certs = x509.load_pem_x509_certificates(cert_data.encode("utf-8"))
    except (ValueError, UnsupportedAlgorithm) as e:
        errors.append(f"Invalid PEM certificate format: {str(e)}")

    # Validate certificate is not expired
    for cert in certs:
        now = datetime.now(timezone.utc)

        if now > cert.not_valid_after_utc:
            errors.append(
                f"Certificate has expired: {cert.not_valid_after_utc}"
            )

    return errors


def build_copy_post_data(
    eda_credential: "models.EdaCredential", new_cred_name: str
) -> dict:
    """Build a POST payload data from an existing EDA Credential object."""
    post_data = model_to_dict(eda_credential)
    # Remove 'id' field from post data
    post_data.pop("id")
    post_data["name"] = new_cred_name

    # Update foreign key fields
    post_data["organization_id"] = post_data.pop("organization")
    post_data["credential_type_id"] = post_data.pop("credential_type")
    # Decrypt 'inputs' field value for post data
    if (
        eda_credential.credential_type
        and eda_credential.credential_type.inputs
    ):
        inputs = (
            eda_credential.inputs.get_secret_value()
            if isinstance(eda_credential.inputs, SecretValue)
            else eda_credential.inputs
        )
        decoded_inputs = inputs_from_store(inputs)
        post_data["inputs"] = decoded_inputs

    return post_data


def _add_file_template_keys(context: dict, files: dict) -> None:
    for key in files.keys():
        parts = key.split(".")
        # case key == "template"
        if len(parts) == 1:
            if "eda" in context and "filename" in context["eda"]:
                continue
            context["eda"] = {"filename": ""}
            continue

        # else case key == "template.file1"
        if "eda" in context and "filename" in context["eda"]:
            if isinstance(context["eda"]["filename"], str):
                continue
            context["eda"]["filename"][parts[1]] = ""
        else:
            context["eda"] = {"filename": {parts[1]: ""}}


def add_default_values_to_user_inputs(
    schema: dict, inputs: dict, section: str = "fields"
) -> dict:
    for field in schema.get(section, []):
        key = field.get("id")
        field_type = field.get("type", "string")
        default_value = field.get("default")

        if key not in inputs:
            if field_type == "string":
                inputs[key] = default_value or ""
            if field_type == "boolean":
                inputs[key] = default_value or False

    return inputs


def get_resolved_secrets(obj: "models.EdaCredential") -> dict:
    external_secrets = get_external_secrets(obj.id)

    result = yaml.safe_load(obj.inputs.get_secret_value())

    for key, value in external_secrets.items():
        result[key] = value
    return result


# X.509 Subject Matching Functions


def _validate_certificate_subject_format(subject_string: str) -> list[str]:
    """Validate certificate subject format using X.509 standard parsing.

    Args:
        subject_string: Subject DN string (example: "CN=example.com,O=Test")

    Returns:
        List of error messages, empty if valid
    """
    if not subject_string or not subject_string.strip():
        return []  # Empty subject is allowed

    errors = []

    try:
        # Normalize whitespace using shared logic
        normalized_subject = _normalize_x509_dn_whitespace(subject_string)

        # Parse using X.509 standard library
        parsed_name = x509.Name.from_rfc4514_string(normalized_subject)

        # Additional validations using parsed X.509 Name
        errors.extend(_validate_x509_name_constraints(parsed_name))

    except ValueError as e:
        errors.append(f"Invalid X.509 DN format: {str(e) or subject_string}")
    except Exception as e:
        errors.append(f"Failed to parse subject DN: {str(e)}")

    return errors


def _validate_x509_name_constraints(parsed_name: Any) -> list[str]:
    """Validate X.509 Name object constraints.

    Args:
        parsed_name: Parsed X.509 Name object

    Returns:
        List of error messages, empty if valid
    """
    errors = []

    # Check for duplicate attributes (except DC which can be repeated)
    attr_counts = {}
    for attr in parsed_name:
        oid_name = (
            attr.oid._name if hasattr(attr.oid, "_name") else str(attr.oid)
        )

        # Allow multiple DC (Domain Component) attributes
        if attr.oid == NameOID.DOMAIN_COMPONENT:
            continue

        attr_counts[oid_name] = attr_counts.get(oid_name, 0) + 1

    duplicates = [name for name, count in attr_counts.items() if count > 1]
    if duplicates:
        errors.append(f"Duplicate attributes not allowed: {duplicates}")

    # Validate country code length
    for attr in parsed_name:
        if attr.oid == NameOID.COUNTRY_NAME and len(attr.value) != 2:
            errors.append(f"Country code must be 2 characters: '{attr.value}'")

    return errors


def validate_x509_subject_match(expected: str, actual: str) -> bool:
    """Validate that actual X.509 subject matches expected subject pattern.

    Uses X.509 standard-compliant DN parsing for attribute-level matching.
    Supports regex patterns and is order-independent per X.509 standards.

    Args:
        expected: Expected subject pattern (may contain regex patterns)
        actual: Actual subject from certificate

    Returns:
        bool: True if actual matches expected pattern, False otherwise
    """
    if not expected or not actual:
        return False

    # Normalize whitespace in DN strings
    expected = _normalize_x509_dn_whitespace(expected)
    actual = _normalize_x509_dn_whitespace(actual)

    # Parse actual DN into X.509 Name object
    try:
        actual_name = x509.Name.from_rfc4514_string(actual)
    except ValueError as e:
        LOGGER.error(f"Invalid actual DN format: '{actual}': {e}")
        return False

    # Parse expected DN manually to handle regex patterns
    expected_attrs = _parse_dn_with_regex_patterns(expected)
    if not expected_attrs:
        LOGGER.error(f"Failed to parse expected DN: '{expected}'")
        return False

    # Check each expected attribute against actual certificate
    for attr_name, pattern_value in expected_attrs:
        # Convert attribute name to OID
        attr_oid = _get_oid_from_name(attr_name)
        if not attr_oid:
            LOGGER.error(f"Unknown attribute name: '{attr_name}'")
            return False

        actual_attrs = actual_name.get_attributes_for_oid(attr_oid)
        if not actual_attrs:
            LOGGER.error(
                f"Required attribute {attr_name} not found in actual subject"
            )
            return False

        # Check if any actual attribute matches the expected pattern
        if not _match_regex_pattern_against_attrs(pattern_value, actual_attrs):
            return False

    return True


def _normalize_x509_dn_whitespace(dn: str) -> str:
    """Normalize whitespace in DN string components.

    Args:
        dn: Distinguished Name string

    Returns:
        str: DN with normalized whitespace
    """
    if not dn:
        return dn

    # Split by comma and normalize each component
    components = []
    for component in dn.split(","):
        component = component.strip()
        if "=" in component:
            attr, value = component.split("=", 1)
            attr = attr.strip()
            value = value.strip()
            components.append(f"{attr}={value}")
        else:
            components.append(component)

    return ",".join(components)


def _parse_dn_with_regex_patterns(dn: str) -> list[tuple[str, str]]:
    """Parse DN string that may contain regex patterns in attribute values.

    Args:
        dn: Distinguished Name string with potential regex patterns

    Returns:
        List of (attribute_name, pattern_value) tuples
    """
    if not dn:
        return []

    attrs = []
    # Split by comma, but be careful of commas inside quoted values
    components = dn.split(",")

    for component in components:
        component = component.strip()
        if "=" not in component:
            continue

        attr_name, value = component.split("=", 1)
        attr_name = attr_name.strip().upper()
        value = value.strip()

        attrs.append((attr_name, value))

    return attrs


def _get_oid_from_name(attr_name: str) -> Optional[Any]:
    """Convert attribute name to OID.

    Args:
        attr_name: Attribute name (e.g., 'CN', 'O', 'OU')

    Returns:
        OID object or None if unknown
    """
    name_to_oid = {
        "CN": NameOID.COMMON_NAME,
        "COMMONNAME": NameOID.COMMON_NAME,
        "O": NameOID.ORGANIZATION_NAME,
        "ORGANIZATIONNAME": NameOID.ORGANIZATION_NAME,
        "OU": NameOID.ORGANIZATIONAL_UNIT_NAME,
        "ORGANIZATIONALUNITNAME": NameOID.ORGANIZATIONAL_UNIT_NAME,
        "C": NameOID.COUNTRY_NAME,
        "COUNTRYNAME": NameOID.COUNTRY_NAME,
        "L": NameOID.LOCALITY_NAME,
        "LOCALITYNAME": NameOID.LOCALITY_NAME,
        "ST": NameOID.STATE_OR_PROVINCE_NAME,
        "STATEORPROVINCENAME": NameOID.STATE_OR_PROVINCE_NAME,
        "STREET": NameOID.STREET_ADDRESS,
        "STREETADDRESS": NameOID.STREET_ADDRESS,
        "DC": NameOID.DOMAIN_COMPONENT,
        "DOMAINCOMPONENT": NameOID.DOMAIN_COMPONENT,
        "EMAIL": NameOID.EMAIL_ADDRESS,
        "EMAILADDRESS": NameOID.EMAIL_ADDRESS,
    }

    return name_to_oid.get(attr_name.upper())


def _match_regex_pattern_against_attrs(
    pattern: str, actual_attrs: list[Any]
) -> bool:
    """Match regex pattern against list of actual attributes.

    Args:
        pattern: Regex pattern string
        actual_attrs: List of actual X.509 attributes

    Returns:
        bool: True if pattern matches any actual attribute
    """
    try:
        regex_pattern = f"^{pattern}$"
        return any(
            re.match(regex_pattern, attr.value, re.IGNORECASE)
            for attr in actual_attrs
        )
    except re.error as e:
        LOGGER.error(f"Invalid regex pattern '{pattern}': {e}")
        return False


def _validate_aes_key(schema: dict, data: str) -> list[str]:
    errors = []
    aes_salt_field = _get_aes_salt_field(schema)
    if aes_salt_field is None:
        errors.append(AES_SALT_ERROR)

    # Validate secret strength
    if not data or len(data.strip()) == 0:
        errors.append("AES encryption secret cannot be empty")
    elif len(data) < MINIMUM_AES_SECRET_LEN:
        errors.append(
            "AES secret must be atleast "
            f"{MINIMUM_AES_SECRET_LEN} characters"
        )

    return errors


def _get_aes_key(
    password: str, salt: str, iterations: int = OWASP_ITERATION_RECOMMENDATION
) -> str:
    try:
        raw_key = hashlib.pbkdf2_hmac(
            "sha256",
            password.encode("utf-8"),
            salt.encode("utf-8"),
            iterations,
            dklen=32,
        )
        return base64.b64encode(raw_key).decode("utf-8")
    except Exception as e:
        LOGGER.error(f"Failed to derive AES key: {e}")
        raise ValidationError(f"Failed to generate encryption key: {str(e)}")


def _get_aes_salt_field(
    schema: dict, section: str = "fields"
) -> Optional[str]:
    for field in schema.get(section, []):
        if "format" in field and field["format"] == "aes_salt":
            return field["id"]
    return None
