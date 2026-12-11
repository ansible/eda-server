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
from pathlib import Path
from unittest import mock

import pytest

from aap_eda.core import enums, models
from aap_eda.core.utils.credential_plugins import PLUGIN_TYPES
from aap_eda.core.utils.credentials import (
    PROTECTED_PASSPHRASE_ERROR,
    SUPPORTED_KEYS_IN_INJECTORS,
    add_default_values_to_user_inputs,
    get_external_sms_skip_fields,
    validate_injectors,
    validate_inputs,
    validate_schema,
)

DATA_DIR = Path(__file__).parent / "data"


def test_validate_schema():
    bad_schema_format = (
        {
            "id": "username",
            "label": "Username",
            "type": "string",
        },
    )

    errors = validate_schema(bad_schema_format)
    assert "schema must be in dict format" in errors

    eda_prefix_id_schema = {
        "fields": [
            {
                "id": "eda_illegal",
                "label": "Username",
                "type": "string",
            },
            {
                "id": "legal",
                "label": "EDA_Username",
                "type": "string",
            },
        ],
    }

    errors = validate_schema(eda_prefix_id_schema)

    assert (
        f"{eda_prefix_id_schema['fields'][0]['id']} should not start with EDA_"
        in errors
    )

    illegal_char_schema = {
        "fields": [
            {
                "id": "illegal++",
                "label": "Username",
                "type": "string",
            },
            {
                "id": "-illegal",
                "label": "Username",
                "type": "string",
            },
        ],
    }

    errors = validate_schema(illegal_char_schema)

    assert (
        f"{illegal_char_schema['fields'][0]['id']} can only contain "
        "alphanumeric and underscore characters" in errors
    )

    missing_field_schemas = {
        "label": {
            "fields": [
                {
                    "id": "username",
                    "type": "string",
                }
            ]
        },
        "id": {
            "fields": [
                {
                    "label": "Username",
                    "type": "string",
                }
            ]
        },
    }
    for missing in missing_field_schemas:
        errors = validate_schema(missing_field_schemas[missing])

        assert f"{missing} must exist and be a string" in errors

    choices_field_schemas = {
        "not_a_list": {
            "fields": [
                {
                    "id": "username",
                    "label": "Username",
                    "type": "string",
                    "choices": "not a list",
                }
            ]
        },
        "list_item_not_a_string": {
            "fields": [
                {
                    "id": "username",
                    "label": "Username",
                    "type": "string",
                    "choices": [1, 2, 3],
                }
            ]
        },
    }

    for choice in choices_field_schemas:
        errors = validate_schema(choices_field_schemas[choice])

        assert "choices must be a list of strings" in errors

    bool_field_schemas = {
        "secret": {
            "fields": [
                {
                    "id": "username",
                    "label": "Username",
                    "type": "string",
                    "secret": "secret",
                }
            ]
        },
        "multiline": {
            "fields": [
                {
                    "id": "username",
                    "label": "Username",
                    "type": "string",
                    "multiline": "multiline",
                }
            ]
        },
    }

    for field in bool_field_schemas:
        errors = validate_schema(bool_field_schemas[field])

        assert f"{field} must be a boolean" in errors

    string_field_schemas = {
        "help_text": {
            "fields": [
                {
                    "id": "username",
                    "label": "Username",
                    "type": "string",
                    "help_text": {"a": "b"},
                }
            ]
        },
        "format": {
            "fields": [
                {
                    "id": "username",
                    "label": "Username",
                    "type": "string",
                    "format": {"a": "b"},
                }
            ]
        },
    }

    for field in string_field_schemas:
        errors = validate_schema(string_field_schemas[field])

        assert f"{field} must be a string" in errors

    bad_required_field_schemas = {
        "fields": [
            {
                "id": "username",
                "label": "Username",
                "type": "string",
            }
        ],
        "required": "not a list",
    }

    errors = validate_schema(bad_required_field_schemas)
    assert "required must be a list of strings" in errors

    missing_fields = ["a", "b"]
    missing_required_field_schemas = {
        "fields": [
            {
                "id": "username",
                "label": "Username",
                "type": "string",
            }
        ],
        "required": missing_fields,
    }

    errors = validate_schema(missing_required_field_schemas)

    for field in missing_fields:
        assert f"required field {field} does not exist" in errors

    required_field_schemas = {
        "fields": [
            {
                "id": "host",
                "label": "Authentication URL",
                "type": "string",
                "help_text": (
                    "Authentication endpoint for the container registry."
                ),
                "default": "quay.io",
            },
            {"id": "username", "label": "Username", "type": "string"},
            {
                "id": "password",
                "label": "Password or Token",
                "type": "string",
                "secret": True,
                "help_text": ("A password or token used to authenticate with"),
            },
            {
                "id": "verify_ssl",
                "label": "Verify SSL",
                "type": "boolean",
                "default": True,
            },
        ],
        "required": ["host"],
    }

    errors = validate_schema(required_field_schemas)
    assert bool(errors) is False

    duplicate_schema = {
        "fields": [
            {
                "id": "host",
                "label": "Red Hat Ansible Automation Platform",
                "type": "string",
                "help_text": (
                    "Red Hat Ansible Automation Platform base URL"
                    " to authenticate with."
                ),
            },
            {
                "id": "host",
                "label": "Duplicate Red Hat Ansible Automation Platform",
                "type": "string",
            },
        ]
    }

    errors = validate_schema(duplicate_schema)
    assert "Duplicate fields: {'host'} found" in errors


@pytest.mark.django_db
def test_validate_inputs(aap_credential_type):
    schema = {
        "fields": [
            {
                "id": "host",
                "label": "Red Hat Ansible Automation Platform",
                "type": "string",
                "help_text": (
                    "Red Hat Ansible Automation Platform base URL"
                    " to authenticate with."
                ),
            },
            {
                "id": "username",
                "label": "Username",
                "type": "string",
                "help_text": (
                    "Red Hat Ansible Automation Platform username id"
                    " to authenticate as.This should not be set if"
                    " an OAuth token is being used."
                ),
            },
            {
                "id": "password",
                "label": "Password",
                "type": "string",
                "secret": True,
            },
            {
                "id": "security_protocol",
                "type": "string",
                "label": "Security Protocol",
                "choices": ["SASL_PLAINTEXT", "SASL_SSL", "PLAINTEXT", "SSL"],
            },
            {
                "id": "oauth_token",
                "label": "OAuth Token",
                "type": "string",
                "secret": True,
                "help_text": (
                    "An OAuth token to use to authenticate with."
                    "This should not be set if username/password"
                    " are being used."
                ),
            },
            {
                "id": "verify_ssl",
                "label": "Verify SSL",
                "type": "boolean",
                "secret": False,
                "default": True,
            },
            {
                "id": "port",
                "label": "Port",
                "type": "string",
                "help_text": "Port number.",
            },
        ],
        "required": ["host"],
    }

    missing_required_inputs = {
        "username": "adam",
        "password": "secret",
    }

    errors = validate_inputs(
        aap_credential_type, schema, missing_required_inputs
    )
    assert "Cannot be blank" in [*errors.values()][0]

    use_default_inputs = {
        "host": "localhost",
        "username": "adam",
        "password": "secret",
    }
    errors = validate_inputs(aap_credential_type, schema, use_default_inputs)
    assert use_default_inputs["verify_ssl"] is True

    good_boolean_inputs = {
        "host": "localhost",
        "verify_ssl": True,
    }
    errors = validate_inputs(aap_credential_type, schema, good_boolean_inputs)
    assert errors == {}

    bad_boolean_inputs = {
        "host": "localhost",
        "verify_ssl": "secret",
    }
    errors = validate_inputs(aap_credential_type, schema, bad_boolean_inputs)
    assert "Must be a boolean" in [*errors.values()][0]

    good_choices_inputs = {
        "host": "localhost",
        "security_protocol": "PLAINTEXT",
    }
    errors = validate_inputs(aap_credential_type, schema, good_choices_inputs)
    assert errors == {}

    bad_choices_inputs = {
        "host": "localhost",
        "security_protocol": "TEST",
    }
    errors = validate_inputs(aap_credential_type, schema, bad_choices_inputs)
    assert [*errors.values()][0][0].startswith("Must be one of the choices")

    bad_string_inputs = {
        "host": "localhost",
        "port": 400,
    }
    errors = validate_inputs(aap_credential_type, schema, bad_string_inputs)
    assert [*errors.values()][0][0].startswith(
        "Input fields must have a boolean or string value"
    )


def test_validate_injectors():
    inputs = {
        "fields": [
            {
                "id": "username",
                "label": "Username",
                "type": "string",
                "default": "adam",
            },
        ]
    }

    injectors = {
        "extra_vars": {
            "keyfile": "{{ keyfile  }}",
            "user": "{{ username  }}",
            "certfile": "{{ my_certificate  }}",
        },
    }

    errors = validate_injectors(inputs, injectors)

    assert errors["injectors"] == [
        "Injector key: keyfile has a value which refers to an undefined key "
        "error: {{ keyfile  }} is undefined",
        "Injector key: certfile has a value which refers to an undefined key "
        "error: {{ my_certificate  }} is undefined",
    ]

    good_injectors = {
        "extra_vars": {
            "user": "{{ username  }}",
        },
    }

    errors = validate_injectors(inputs, good_injectors)
    assert errors == {}

    inputs = {"fields": [{"id": "username", "label": "User Name"}]}

    bad_injectors = {"extra_vars": [{"key2": "{{ adam }}"}]}
    errors = validate_injectors(inputs, bad_injectors)
    assert "extra_vars must be a dict type" in errors["injectors"]

    bad_injectors = {"name": "fred"}
    errors = validate_injectors(inputs, bad_injectors)
    assert (
        "Injectors must have keys defined in "
        f"{sorted(SUPPORTED_KEYS_IN_INJECTORS)}" in errors["injectors"]
    )

    valid_injectors = {"extra_vars": {"username": "fred"}}
    errors = validate_injectors(inputs, valid_injectors)
    assert errors == {}


@pytest.mark.parametrize(
    ("phrase", "key_file", "decision"),
    [
        ("password", DATA_DIR / "demo1", True),
        (None, DATA_DIR / "demo1", False),
        ("password", None, False),
        (None, DATA_DIR / "demo2", True),
    ],
)
@pytest.mark.django_db
def test_validate_ssh_keys(phrase, key_file, decision, aap_credential_type):
    if key_file:
        with open(key_file) as f:
            data = f.read()
    else:
        data = "dummy data"

    schema = {
        "fields": [
            {
                "id": "ssh_key_data",
                "type": "string",
                "label": "SCM Private Key",
                "format": "ssh_private_key",
                "secret": True,
                "multiline": True,
            },
            {
                "id": "ssh_key_unlock",
                "type": "string",
                "label": "Private Key Passphrase",
                "secret": True,
            },
        ]
    }

    inputs = {"ssh_key_data": data}

    if phrase:
        inputs["ssh_key_unlock"] = phrase

    errors = validate_inputs(aap_credential_type, schema, inputs)

    if decision:
        assert errors == {}
    else:
        assert bool(errors) is True
        for key, value in errors.items():
            if PROTECTED_PASSPHRASE_ERROR in value:
                assert key == "inputs.ssh_key_unlock"
            else:
                assert key == "inputs.ssh_key_data"


@pytest.mark.django_db
def test_validate_ssh_keys_without_phrase(aap_credential_type):
    schema = {
        "fields": [
            {
                "id": "ssh_key_data",
                "type": "string",
                "label": "SCM Private Key",
                "format": "ssh_private_key",
                "secret": True,
                "multiline": True,
            },
        ]
    }

    key_file = DATA_DIR / "demo1"

    with open(key_file) as f:
        data = f.read()

    inputs = {"ssh_key_data": data}
    errors = validate_inputs(aap_credential_type, schema, inputs)
    assert errors == {}


@pytest.mark.parametrize(
    ("key_file", "status_message"),
    [
        (DATA_DIR / "public_key.asc", ""),
        (DATA_DIR / "private_key.asc", "Key is not a public key"),
        (DATA_DIR / "invalid_key.asc", "No valid GPG data found"),
    ],
)
@pytest.mark.django_db
def test_validate_gpg_keys(key_file, status_message, aap_credential_type):
    with open(key_file) as f:
        data = f.read()

    schema = {
        "fields": [
            {
                "id": "gpg_public_key",
                "label": "GPG Public Key",
                "type": "string",
                "secret": True,
                "multiline": True,
                "help_text": (
                    "GPG Public Key used to validate content signatures."
                ),
            },
        ]
    }
    inputs = {"gpg_public_key": data}

    errors = validate_inputs(aap_credential_type, schema, inputs)

    if errors.get("inputs.gpg_public_key"):
        message = errors.get("inputs.gpg_public_key")[0]
        assert message.startswith(status_message)


@mock.patch("gnupg.GPG")
@pytest.mark.django_db
def test_validate_gpg_keys_with_exceptions(
    mock_gpg: mock.Mock, aap_credential_type
):
    def raise_exception(*args, **kwargs):
        raise OSError("Unable to run gpg")

    mock_gpg.side_effect = raise_exception

    schema = {
        "fields": [
            {
                "id": "gpg_public_key",
                "label": "GPG Public Key",
                "type": "string",
                "secret": True,
                "multiline": True,
                "help_text": (
                    "GPG Public Key used to validate content signatures."
                ),
            },
        ]
    }
    inputs = {"gpg_public_key": "corrupted_data"}

    errors = validate_inputs(aap_credential_type, schema, inputs)

    assert errors.get("inputs.gpg_public_key")[0].startswith(
        "Failed to validate GPG key: Unable to run gpg"
    )


@pytest.mark.django_db
def test_validate_registry_host_name(aap_credential_type):
    registry_credential_type = models.CredentialType.objects.get(
        name=enums.DefaultCredentialType.REGISTRY
    )

    schema = {
        "fields": [
            {
                "id": "host",
                "type": "string",
                "label": "Authentication URL",
                "default": "quay.io",
                "help_text": (
                    "Authentication endpoint for the container registry."
                ),
            },
        ]
    }

    # Valid host name but not a registry credential type.
    errors = validate_inputs(
        aap_credential_type, schema, {"host": "valid.name"}
    )
    assert not errors

    # Valid host name passing registry credential type.
    errors = validate_inputs(
        registry_credential_type,
        schema,
        {"host": "valid.name"},
    )
    assert not errors

    # Invalid host name but not passing a registry credential type.
    errors = validate_inputs(
        aap_credential_type, schema, {"host": "invalid@name"}
    )
    assert not errors

    # Invalid host name passing registry credential type.
    errors = validate_inputs(
        registry_credential_type,
        schema,
        {"host": "invalid@name"},
    )
    assert "Host format invalid" in errors["inputs.host"]


@pytest.mark.django_db
def test_add_default_values_to_user_inputs():
    user_inputs = {"host": "https://eda_controller_url"}
    schema = {
        "fields": [
            {
                "id": "host",
                "label": "Red Hat Ansible Automation Platform",
                "type": "string",
            },
            {
                "id": "username",
                "label": "Username",
                "type": "string",
                "default": "sysadmin",
                "help_text": (
                    "Red Hat Ansible Automation Platform username id"
                    " to authenticate as.This should not be set if"
                    " an OAuth token is being used."
                ),
            },
            {
                "id": "need_password",
                "label": "Need Password",
                "type": "boolean",
                "default": True,
                "secret": True,
            },
            {
                "id": "oauth_token",
                "label": "OAuth Token",
                "type": "string",
                "secret": True,
                "help_text": (
                    "An OAuth token to use to authenticate with."
                    "This should not be set if username/password"
                    " are being used."
                ),
            },
            {
                "id": "verify_ssl",
                "label": "Verify SSL",
                "type": "boolean",
                "secret": False,
            },
        ],
        "required": ["host"],
    }
    add_default_values_to_user_inputs(schema, user_inputs)
    assert list(user_inputs.keys()) == [
        "host",
        "username",
        "need_password",
        "oauth_token",
        "verify_ssl",
    ]
    assert list(user_inputs.values()) == [
        "https://eda_controller_url",
        "sysadmin",
        True,
        "",
        False,
    ]


AES_SCHEMA = {
    "fields": [
        {
            "id": "primary_key",
            "label": "Primary Key",
            "type": "string",
            "format": "aes_key",
            "secret": True,
        },
        {
            "id": "aes_salt",
            "label": "Salt",
            "type": "string",
            "format": "aes_salt",
            "secret": True,
            "default": "",
        },
    ],
}


@pytest.mark.django_db
def test_validate_inputs_aes_salt_auto_generated_without_value(
    aap_credential_type,
):
    """The auto-managed aes_salt field is populated even though the
    caller never supplies a value for it (user_input is None)."""
    inputs = {"primary_key": "a-valid-secret-123"}
    errors = validate_inputs(aap_credential_type, AES_SCHEMA, inputs)

    assert errors == {}
    assert inputs["aes_salt"] is not None
    assert len(inputs["aes_salt"]) == 64
    assert inputs["primary_key"] != "a-valid-secret-123"


@pytest.mark.django_db
def test_validate_inputs_aes_key_wrong_type_does_not_crash(
    aap_credential_type,
):
    """A non-string value for an aes_key field must be reported as a
    normal field error, not raise while trying to derive a key from it.
    """
    inputs = {"primary_key": 123}
    errors = validate_inputs(aap_credential_type, AES_SCHEMA, inputs)

    assert "inputs.primary_key" in errors
    assert "boolean or string value" in errors["inputs.primary_key"][0]
    # Salt bookkeeping still runs for the rest of the schema.
    assert inputs["aes_salt"] is not None


@pytest.mark.django_db
def test_validate_inputs_with_skip_fields(aap_credential_type):
    """Test skip_fields parameter skips validation for specified fields."""
    schema = {
        "fields": [
            {
                "id": "password",
                "label": "Password",
                "secret": True,
            },
            {
                "id": "username",
                "label": "Username",
            },
        ],
        "required": ["password", "username"],
    }

    # Without skip_fields, empty password should error
    errors = validate_inputs(
        credential_type=aap_credential_type,
        schema=schema,
        inputs={"password": "", "username": "admin"},
    )
    assert "inputs.password" in errors
    assert "Cannot be blank" in str(errors["inputs.password"])

    # With skip_fields, password validation should be skipped
    errors = validate_inputs(
        credential_type=aap_credential_type,
        schema=schema,
        inputs={"password": "", "username": "admin"},
        skip_fields={"password"},
    )
    assert "inputs.password" not in errors
    assert errors == {}


@pytest.mark.django_db
def test_validate_inputs_with_skip_fields_pem_format(aap_credential_type):
    """Test that skip_fields skips PEM format validation."""
    schema = {
        "fields": [
            {
                "id": "ssh_key",
                "label": "SSH Key",
                "format": "ssh_private_key",
                "secret": True,
            },
            {
                "id": "username",
                "label": "Username",
            },
        ],
        "required": ["ssh_key", "username"],
    }

    # Without skip_fields, invalid PEM should error
    errors = validate_inputs(
        credential_type=aap_credential_type,
        schema=schema,
        inputs={"ssh_key": "INVALID PEM DATA", "username": "admin"},
    )
    assert "inputs.ssh_key" in errors

    # With skip_fields, invalid PEM should NOT error
    errors = validate_inputs(
        credential_type=aap_credential_type,
        schema=schema,
        inputs={"ssh_key": "INVALID PEM DATA", "username": "admin"},
        skip_fields={"ssh_key"},
    )
    assert "inputs.ssh_key" not in errors
    assert errors == {}


@pytest.mark.django_db
def test_validate_inputs_with_skip_fields_multiple(aap_credential_type):
    """Test skipping validation for multiple fields."""
    schema = {
        "fields": [
            {
                "id": "field1",
                "label": "Field 1",
                "format": "ssh_private_key",
            },
            {
                "id": "field2",
                "label": "Field 2",
                "format": "pem_certificate",
            },
            {
                "id": "field3",
                "label": "Field 3",
            },
        ],
        "required": ["field1", "field2", "field3"],
    }

    # Skip field1 and field2, but not field3
    errors = validate_inputs(
        credential_type=aap_credential_type,
        schema=schema,
        inputs={
            "field1": "INVALID",
            "field2": "INVALID",
            "field3": "",  # Should error
        },
        skip_fields={"field1", "field2"},
    )

    # Only field3 should have errors
    assert "inputs.field1" not in errors
    assert "inputs.field2" not in errors
    assert "inputs.field3" in errors


@pytest.mark.django_db
def test_validate_inputs_skip_fields_with_valid_data(aap_credential_type):
    """Test that skip_fields works when field has valid data."""
    schema = {
        "fields": [
            {
                "id": "password",
                "label": "Password",
                "secret": True,
            },
        ],
        "required": ["password"],
    }

    # Field is in skip_fields but has valid data - should still skip
    errors = validate_inputs(
        credential_type=aap_credential_type,
        schema=schema,
        inputs={"password": "valid_password"},
        skip_fields={"password"},
    )
    assert errors == {}


@pytest.mark.parametrize("plugin_name", sorted(PLUGIN_TYPES.keys()))
@pytest.mark.django_db
def test_validate_inputs_external_sms_placeholder(
    plugin_name, aap_credential_type
):
    """Test external SMS placeholder values trigger skip_fields behavior.

    Every registered external SMS plugin name must be recognized by the
    placeholder detection, so the ssh_key field is isolated into
    skip_fields and its (otherwise invalid) PEM data is not validated.
    """
    schema = {
        "fields": [
            {
                "id": "ssh_key",
                "label": "SSH Key",
                "format": "ssh_private_key",
                "secret": True,
            },
            {
                "id": "username",
                "label": "Username",
            },
        ],
        "required": ["ssh_key", "username"],
    }

    # External SMS placeholder should not validate as PEM
    placeholder_value = f"Value is managed by {plugin_name}: Hashi..."
    inputs = {"ssh_key": placeholder_value, "username": "admin"}
    skip_fields = get_external_sms_skip_fields(inputs)

    assert skip_fields == {"ssh_key"}

    errors = validate_inputs(
        credential_type=aap_credential_type,
        schema=schema,
        inputs=inputs,
        skip_fields=skip_fields,
    )

    # Should not error on SSH key
    assert "inputs.ssh_key" not in errors
    assert errors == {}


@pytest.mark.django_db
def test_validate_inputs_external_sms_placeholder_unknown_plugin(
    aap_credential_type,
):
    """Placeholders naming an unrecognized plugin are not skipped.

    Only values matching "Value is managed by {plugin}: ..." for a
    plugin registered in PLUGIN_TYPES should be isolated into
    skip_fields. A similarly-formatted value naming an unknown plugin
    must still be validated normally (and fail PEM validation here).
    """
    schema = {
        "fields": [
            {
                "id": "ssh_key",
                "label": "SSH Key",
                "format": "ssh_private_key",
                "secret": True,
            },
            {
                "id": "username",
                "label": "Username",
            },
        ],
        "required": ["ssh_key", "username"],
    }

    placeholder_value = "Value is managed by not_a_real_plugin: Hashi..."
    inputs = {"ssh_key": placeholder_value, "username": "admin"}
    skip_fields = get_external_sms_skip_fields(inputs)

    assert skip_fields == set()

    errors = validate_inputs(
        credential_type=aap_credential_type,
        schema=schema,
        inputs=inputs,
        skip_fields=skip_fields,
    )

    assert "inputs.ssh_key" in errors


@pytest.mark.parametrize("plugin_name", sorted(PLUGIN_TYPES.keys()))
@pytest.mark.django_db
def test_validate_inputs_mixed_placeholder_and_valid(
    plugin_name, aap_credential_type
):
    """Test validation with mix of placeholder and valid data.

    Only the field holding a recognized-plugin placeholder should be
    isolated into skip_fields; the other field is validated normally.
    """
    schema = {
        "fields": [
            {
                "id": "ssh_key",
                "label": "SSH Key",
                "format": "ssh_private_key",
                "secret": True,
            },
            {
                "id": "password",
                "label": "Password",
                "secret": True,
            },
        ],
        "required": ["ssh_key", "password"],
    }

    # ssh_key is placeholder (skipped), password is empty (should error)
    inputs = {
        "ssh_key": f"Value is managed by {plugin_name}: Hashi",
        "password": "",
    }
    skip_fields = get_external_sms_skip_fields(inputs)
    assert skip_fields == {"ssh_key"}

    errors = validate_inputs(
        credential_type=aap_credential_type,
        schema=schema,
        inputs=inputs,
        skip_fields=skip_fields,
    )

    # Only password should error
    assert "inputs.ssh_key" not in errors
    assert "inputs.password" in errors
