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
from typing import Optional
from unittest.mock import patch

import pytest
from ansible_base.lib.metadata import (
    TIER2_PATTERN_DESCRIPTION as _TIER2_DESC,
    build_tier2_frontend_pattern as _build_tier2,
)
from django.test import override_settings
from pytest_lazy_fixtures import lf as lazy_fixture
from rest_framework import status
from rest_framework.test import APIClient

from aap_eda.core import enums, models
from aap_eda.core.utils.credentials import SUPPORTED_KEYS_IN_INJECTORS
from tests.integration.constants import api_url_v1

INPUT = {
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

INPUT_SANS_TYPE = {
    "fields": [
        {
            "id": "host",
            "label": "Authentication URL",
            "help_text": (
                "Authentication endpoint for the container registry."
            ),
            "default": "quay.io",
        },
        {"id": "username", "label": "Username", "type": "string"},
        {
            "id": "password",
            "label": "Password or Token",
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

EXTERNAL_CREDENTIAL_INPUT = {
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
    "metadata": [
        {
            "id": "secret_backend",
            "label": "Name of Secret Backend",
            "type": "string",
            "help_text": ("The name of the kv secret backend"),
        },
        {
            "id": "secret_path",
            "label": "Path to secret",
            "type": "string",
        },
    ],
    "required": ["host", "secret_backend"],
}

AES_INPUT = {
    "fields": [
        {
            "id": "primary_key",
            "label": "Primary Key",
            "type": "string",
            "help_text": ("Primary AES Encryption String"),
            "format": "aes_key",
            "secret": True,
            "default": "",
        },
        {
            "id": "secondary_key",
            "label": "Secondary Key",
            "type": "string",
            "help_text": ("Secondary AES Encryption String"),
            "format": "aes_key",
            "secret": True,
            "default": "",
        },
        {
            "id": "aes_salt",
            "label": "AES Salt",
            "type": "string",
            "help_text": ("Auto AES Salt"),
            "hidden": True,
            "format": "aes_salt",
            "secret": True,
            "default": "",
        },
        {"id": "username", "label": "Username", "type": "string"},
    ],
}

INVALID_AES_INPUT = {
    "fields": [
        {
            "id": "primary_key",
            "label": "Primary Key",
            "type": "string",
            "help_text": ("Primary AES Encryption String"),
            "format": "aes_key",
            "secret": True,
            "default": "",
        },
        {
            "id": "secondary_key",
            "label": "Secondary Key",
            "type": "string",
            "help_text": ("Secondary AES Encryption String"),
            "format": "aes_key",
            "secret": True,
            "default": "",
        },
        {"id": "username", "label": "Username", "type": "string"},
    ],
}

INVALID_FORMAT_INPUT = {
    "fields": [
        {
            "id": "primary_key",
            "label": "Primary Key",
            "type": "string",
            "help_text": ("Primary AES Encryption String"),
            "format": "unknown",
            "secret": True,
            "default": "",
        },
        {"id": "username", "label": "Username", "type": "string"},
    ],
}


@pytest.mark.django_db
@pytest.mark.parametrize(
    ("inputs", "injectors"),
    [
        (
            EXTERNAL_CREDENTIAL_INPUT,
            {},
        ),
        (
            {},
            {},
        ),
        (
            INPUT,
            {},
        ),
        (
            {},
            {
                "extra_vars": {
                    "host": "localhost",
                    "username": "adam",
                    "password": "password",
                    "verify_ssl": False,
                }
            },
        ),
        (
            AES_INPUT,
            {
                "extra_vars": {
                    "drools_primary_key": "localhost",
                    "drools_secondary_key": "adam",
                }
            },
        ),
    ],
)
def test_create_credential_type(
    superuser_client: APIClient, inputs, injectors
):
    data_in = {
        "name": "credential_type_1",
        "description": "desc here",
        "inputs": inputs,
        "injectors": injectors,
    }

    response = superuser_client.post(
        f"{api_url_v1}/credential-types/", data=data_in
    )
    assert response.status_code == status.HTTP_201_CREATED
    assert response.data["name"] == "credential_type_1"


@pytest.mark.django_db
@pytest.mark.parametrize(
    ("client", "expected_code"),
    [
        pytest.param(
            lazy_fixture("admin_client"),
            status.HTTP_403_FORBIDDEN,
            id="org_admin",
        ),
        pytest.param(
            lazy_fixture("base_client"),
            status.HTTP_401_UNAUTHORIZED,
            id="no_authenticated",
        ),
    ],
)
def test_create_credential_type_no_superuser(
    client: APIClient, expected_code: int
):
    injectors = {
        "extra_vars": {
            "host": "localhost",
            "username": "adam",
            "password": "password",
            "verify_ssl": False,
        }
    }
    data_in = {
        "name": "credential_type_1",
        "description": "desc here",
        "inputs": INPUT,
        "injectors": injectors,
    }

    response = client.post(f"{api_url_v1}/credential-types/", data=data_in)
    assert response.status_code == expected_code


@pytest.mark.django_db
def test_create_credential_type_sans_type(superuser_client: APIClient):
    injectors = {
        "extra_vars": {
            "host": "localhost",
            "username": "adam",
            "password": "password",
            "verify_ssl": False,
        }
    }
    data_in = {
        "name": "credential_type_1",
        "description": "desc here",
        "inputs": INPUT_SANS_TYPE,
        "injectors": injectors,
    }

    response = superuser_client.post(
        f"{api_url_v1}/credential-types/", data=data_in
    )
    assert response.status_code == status.HTTP_201_CREATED
    assert response.data["name"] == "credential_type_1"
    assert response.data["inputs"]["fields"][0]["type"] == "string"
    assert response.data["inputs"]["fields"][1]["type"] == "string"
    assert response.data["inputs"]["fields"][2]["type"] == "string"
    assert response.data["inputs"]["fields"][3]["type"] == "boolean"


@pytest.mark.django_db
@pytest.mark.parametrize(
    ("inputs", "injectors", "error_key", "error_message"),
    [
        (
            {"a": "b"},
            {"a": "b"},
            "injectors",
            "Injectors must have keys defined in "
            f"{sorted(SUPPORTED_KEYS_IN_INJECTORS)}",
        ),
        (
            {"fields": {"id": "username"}},
            {"username": "fred"},
            "inputs",
            "'fields' must be a list",
        ),
        (
            {"fields": [{"id": "username"}]},
            {"username": "fred"},
            "inputs",
            "label must exist and be a string",
        ),
        (
            {
                "fields": [
                    {
                        "id": "username",
                        "label": "Username",
                        "type": "string",
                        "default": "adam",
                    },
                ]
            },
            {
                "extra_vars": {
                    "keyfile": "{{ keyfile  }}",
                },
            },
            "injectors",
            "Injector key: keyfile has a value which refers to an undefined "
            "key error",
        ),
        (
            {},
            {
                "extra_vars": {
                    "eda": "123",
                },
            },
            "injectors",
            (
                "Extra vars key 'eda' cannot be one of these "
                "reserved keys 'ansible, eda'"
            ),
        ),
        (
            {},
            {
                "extra_vars": {
                    "ansible": "123",
                },
            },
            "injectors",
            (
                "Extra vars key 'ansible' cannot be one of "
                "these reserved keys 'ansible, eda'"
            ),
        ),
        (
            INVALID_AES_INPUT,
            {},
            "inputs",
            (
                "When using format aes_key you need another field "
                "with format aes_salt to store the salt"
            ),
        ),
        (
            INVALID_FORMAT_INPUT,
            {},
            "inputs",
            (
                "invalid format: unknown for field primary_key "
                "must be one of aes_key aes_salt binary_base64 "
                "pem_certificate ssh_private_key url vault_id"
            ),
        ),
    ],
)
def test_create_credential_type_with_schema_validate_errors(
    superuser_client: APIClient, inputs, injectors, error_key, error_message
):
    data_in = {
        "name": "credential_type_1",
        "description": "desc here",
        "inputs": inputs,
        "injectors": injectors,
    }

    response = superuser_client.post(
        f"{api_url_v1}/credential-types/", data=data_in
    )
    assert response.status_code == status.HTTP_400_BAD_REQUEST
    assert error_message in str(response.data[error_key])


VALID_DEFAULT_SCHEMA = {
    "fields": [
        {
            "id": "host",
            "label": "Authentication URL",
            "type": "string",
            "default": "quay.io",
        },
        {
            "id": "verify_ssl",
            "label": "Verify SSL",
            "type": "boolean",
            "default": True,
        },
    ]
}

INVALID_DEFAULT_SCHEMA = {
    "fields": [
        {
            "id": "host",
            "label": "Authentication URL",
            "type": "string",
            "default": 123,
        },
        {
            "id": "verify_ssl",
            "label": "Verify SSL",
            "type": "boolean",
            "default": "yes",
        },
    ]
}


@pytest.mark.django_db
@pytest.mark.parametrize(
    "schema,expected_status",
    [
        (VALID_DEFAULT_SCHEMA, status.HTTP_201_CREATED),
        (INVALID_DEFAULT_SCHEMA, status.HTTP_400_BAD_REQUEST),
    ],
)
def test_validate_default_values_in_credential_type(
    superuser_client, schema, expected_status
):
    """Ensure 'default' key only accepts string or boolean values."""

    data_in = {
        "name": f"credential_type_test_{expected_status}",
        "description": "Testing default field type validation",
        "inputs": schema,
        "injectors": {},
    }

    response = superuser_client.post(
        f"{api_url_v1}/credential-types/", data=data_in
    )

    assert response.status_code == expected_status

    if expected_status == status.HTTP_400_BAD_REQUEST:
        # Check the error message for clarity
        assert any(
            "default" in str(msg).lower() for msg in response.data.values()
        ), f"Expected 'default' validation error, got: {response.data}"


@pytest.mark.django_db
def test_retrieve_credential_type(user_client: APIClient):
    obj = models.CredentialType.objects.create(
        name="type1", inputs={"fields": [{"a": "b"}]}, injectors={}
    )
    response = user_client.get(f"{api_url_v1}/credential-types/{obj.id}/")
    assert response.status_code == status.HTTP_200_OK


@pytest.mark.django_db
def test_retrieve_credential_type_no_auth(
    base_client: APIClient, credential_type: models.CredentialType
):
    response = base_client.get(
        f"{api_url_v1}/credential-types/{credential_type.id}/"
    )
    assert response.status_code == status.HTTP_401_UNAUTHORIZED


@pytest.mark.django_db
def test_list_credential_types(superuser_client: APIClient):
    objects = models.CredentialType.objects.bulk_create(
        [
            models.CredentialType(
                name="type1", inputs={"fields": [{"a": "b"}]}, injectors={}
            ),
            models.CredentialType(
                name="type2", inputs={"fields": [{"1": "2"}]}, injectors={}
            ),
        ]
    )
    response = superuser_client.get(f"{api_url_v1}/credential-types/")
    assert response.status_code == status.HTTP_200_OK
    assert len(objects) == 2


@pytest.mark.django_db
def test_list_credential_types_filter_name_contains(
    admin_client: APIClient,
    aap_credential_type,
):
    """Name filter is a case-insensitive substring match (AAP-81333)."""
    response = admin_client.get(f"{api_url_v1}/credential-types/?name=Ansible")
    assert response.status_code == status.HTTP_200_OK
    names = [item["name"] for item in response.json()["results"]]
    assert aap_credential_type.name in names
    assert enums.DefaultCredentialType.AAP in names

    prefix_response = admin_client.get(
        f"{api_url_v1}/credential-types/?name=Red Hat"
    )
    prefix_names = [item["name"] for item in prefix_response.json()["results"]]
    assert aap_credential_type.name in prefix_names

    empty_response = admin_client.get(
        f"{api_url_v1}/credential-types/?name=does-not-exist"
    )
    assert empty_response.status_code == status.HTTP_200_OK
    assert empty_response.json()["results"] == []


@pytest.mark.django_db
def test_delete_managed_credential_type(superuser_client: APIClient):
    obj = models.CredentialType.objects.create(
        name="type1",
        inputs={"fields": [{"a": "b"}]},
        injectors={},
        managed=True,
    )
    response = superuser_client.delete(
        f"{api_url_v1}/credential-types/{obj.id}/"
    )
    assert response.status_code == status.HTTP_400_BAD_REQUEST


@pytest.mark.django_db
def test_delete_credential_type(superuser_client: APIClient):
    obj = models.CredentialType.objects.create(
        name="type1",
        inputs={"fields": [{"a": "b"}]},
        injectors={},
        managed=False,
    )
    response = superuser_client.delete(
        f"{api_url_v1}/credential-types/{obj.id}/"
    )
    assert response.status_code == status.HTTP_204_NO_CONTENT


@pytest.mark.django_db
def test_delete_credential_type_with_credentials(
    superuser_client: APIClient,
    default_organization: models.Organization,
    preseed_credential_types,
):
    credential_type = models.CredentialType.objects.create(
        name="user_type",
        inputs={"fields": [{"id": "username"}]},
        injectors={},
        managed=False,
    )

    models.EdaCredential.objects.create(
        name="credential-1",
        inputs={"username": "adam"},
        credential_type=credential_type,
        organization=default_organization,
    )

    response = superuser_client.delete(
        f"{api_url_v1}/credential-types/{credential_type.id}/"
    )
    assert response.status_code == status.HTTP_409_CONFLICT
    assert (
        f"CredentialType {credential_type.name} is used by credentials"
        in response.data["errors"]
    )


@pytest.mark.django_db
@pytest.mark.parametrize(
    "new_inputs",
    [{}, {"c": "d"}, {"username": "fred"}],
)
def test_partial_update_inputs_credential_type(
    superuser_client: APIClient,
    new_inputs,
):
    obj = models.CredentialType.objects.create(
        name="type",
        inputs={"fields": [{"id": "username", "label": "Username"}]},
        injectors={},
        managed=False,
    )
    data = {
        "inputs": new_inputs,
        "injectors": {"extra_vars": {"username": "Fred"}},
    }
    response = superuser_client.patch(
        f"{api_url_v1}/credential-types/{obj.id}/", data=data
    )
    assert response.status_code == status.HTTP_200_OK

    obj.refresh_from_db()
    assert obj.inputs == new_inputs


@pytest.mark.django_db
@pytest.mark.parametrize(
    ("new_injectors", "status_code", "message"),
    [
        (
            {},
            status.HTTP_200_OK,
            None,
        ),
        (
            {"extra_vars": {"username": "Adam"}},
            status.HTTP_200_OK,
            None,
        ),
        (
            {"c": "d"},
            status.HTTP_400_BAD_REQUEST,
            (
                "Injectors must have keys defined in "
                f"{sorted(SUPPORTED_KEYS_IN_INJECTORS)}"
            ),
        ),
        (
            {"extra_vars": {"username": "{{ name }}"}},
            status.HTTP_400_BAD_REQUEST,
            "Injector key: username has a value which refers to an undefined "
            "key error",
        ),
    ],
)
def test_partial_update_injectors_credential_type(
    superuser_client: APIClient,
    new_injectors,
    status_code,
    message,
):
    obj = models.CredentialType.objects.create(
        name="type",
        inputs={"fields": [{"id": "username", "label": "Username"}]},
        injectors={"extra_vars": {"username": "Fred"}},
        managed=False,
    )
    data = {"injectors": new_injectors}
    response = superuser_client.patch(
        f"{api_url_v1}/credential-types/{obj.id}/", data=data
    )
    assert response.status_code == status_code

    if status_code == status.HTTP_200_OK:
        obj.refresh_from_db()
        assert obj.injectors == new_injectors
    else:
        assert message in str(response.data["injectors"])


@pytest.mark.django_db
def test_update_managed_credential_type(
    superuser_client: APIClient, preseed_credential_types
):
    scm = models.CredentialType.objects.get(
        name=enums.DefaultCredentialType.SOURCE_CONTROL,
    )
    data = {"name": "new_name"}
    response = superuser_client.patch(
        f"{api_url_v1}/credential-types/{scm.id}/", data=data
    )
    assert response.status_code == status.HTTP_400_BAD_REQUEST
    assert (
        "Managed credential type cannot be updated" in response.data["errors"]
    )


@pytest.mark.django_db
@pytest.mark.parametrize(
    ("data", "status_code", "key", "message"),
    [
        (
            {"name": "new_name"},
            status.HTTP_200_OK,
            "name",
            None,
        ),
        (
            {"injectors": {"user_name": "changed"}},
            status.HTTP_400_BAD_REQUEST,
            "injectors",
            (
                "Modifications to injectors are not allowed for "
                "credential types that are in use"
            ),
        ),
        (
            {"inputs": {"id": "user_password"}},
            status.HTTP_400_BAD_REQUEST,
            "inputs",
            (
                "Modifications to inputs are not allowed for "
                "credential types that are in use"
            ),
        ),
        (
            {
                "name": "new_name",
                "inputs": {"id": "user_password"},
                "injectors": {"user_password": "secret"},
            },
            status.HTTP_400_BAD_REQUEST,
            "inputs",
            (
                "Modifications to inputs are not allowed for "
                "credential types that are in use"
            ),
        ),
    ],
)
def test_update_credential_type_with_created_credentials(
    superuser_client: APIClient,
    default_organization: models.Organization,
    preseed_credential_types,
    data,
    status_code,
    key,
    message,
):
    user_type = models.CredentialType.objects.create(
        name="user_type",
        inputs={"fields": [{"id": "username"}]},
        injectors={},
        managed=False,
    )
    models.EdaCredential.objects.create(
        name="test-eda-credential",
        inputs={"username": "adam"},
        credential_type_id=user_type.id,
        organization=default_organization,
    )

    response = superuser_client.patch(
        f"{api_url_v1}/credential-types/{user_type.id}/", data=data
    )
    assert response.status_code == status_code
    if message is not None:
        assert message in response.data[key]


@pytest.mark.django_db
def test_credential_types_based_on_namespace(
    admin_client: APIClient,
    preseed_credential_types,
):
    response = admin_client.get(
        f"{api_url_v1}/credential-types/?namespace=event_stream"
    )
    assert response.status_code == status.HTTP_200_OK
    data = response.json()
    for credential_type in data["results"]:
        assert credential_type["namespace"] == "event_stream"


@pytest.mark.django_db
@pytest.mark.parametrize(
    ("inputs", "injectors", "status_code", "key", "message"),
    [
        (
            {
                "fields": [
                    {"id": "cert", "label": "Certificate", "type": "string"},
                    {"id": "key", "label": "Key", "type": "string"},
                ]
            },
            {
                "file": {
                    "template.cert_file": "[mycert]\n{{ cert }}",
                    "template.key_file": "[mykey]\n{{ key }}",
                },
            },
            status.HTTP_201_CREATED,
            "",
            None,
        ),
        (
            {
                "fields": [
                    {"id": "cert", "label": "Certificate", "type": "string"},
                    {"id": "key", "label": "Key", "type": "string"},
                ]
            },
            {
                "file": {
                    "template.cert_file": "[mycert]\n{{ cert }}",
                    "xyz.cert_file": "[mykey]\n{{ key }}",
                },
            },
            status.HTTP_400_BAD_REQUEST,
            "injectors",
            ("Injector file key: xyz.cert_file should start with template"),
        ),
        (
            {
                "fields": [
                    {"id": "cert", "label": "Certificate", "type": "string"},
                    {"id": "key", "label": "Key", "type": "string"},
                ]
            },
            {
                "file": {
                    "template": "[mycert]\n{{ cert }}",
                },
            },
            status.HTTP_201_CREATED,
            "",
            None,
        ),
        (
            {
                "fields": [
                    {"id": "cert", "label": "Certificate", "type": "string"},
                    {"id": "key", "label": "Key", "type": "string"},
                ]
            },
            {
                "file": {
                    "template.cert_file": "[mycert]\n{{ cert }}",
                    "template.cert_file.abc": "[mykey]\n{{ key }}",
                },
            },
            status.HTTP_400_BAD_REQUEST,
            "injectors",
            (
                "Injector file key: template.cert_file.abc "
                "cannot contain multiple dots"
            ),
        ),
        (
            {
                "fields": [
                    {"id": "cert", "label": "Certificate", "type": "string"},
                    {"id": "key", "label": "Key", "type": "string"},
                ]
            },
            {
                "file": {
                    "template.cert_file": "[mycert]\n{{ cert }}",
                    "template": "[mykey]\n{{ key }}",
                },
            },
            status.HTTP_400_BAD_REQUEST,
            "injectors",
            (
                "Injector file key: template cannot be mixed "
                "with fully qualified keys"
            ),
        ),
        (
            {
                "fields": [
                    {"id": "cert", "label": "Certificate", "type": "string"},
                    {"id": "key", "label": "Key", "type": "string"},
                ]
            },
            {
                "file": {
                    "template": "[mykey]\n{{ key }}",
                    "template.cert_file": "[mycert]\n{{ cert }}",
                },
            },
            status.HTTP_400_BAD_REQUEST,
            "injectors",
            (
                "Injector file key: template.cert_file "
                "cannot be mixed with template key"
            ),
        ),
    ],
)
def test_create_credential_type_with_file(
    superuser_client: APIClient,
    inputs: dict,
    injectors: dict,
    status_code: int,
    key: str,
    message: Optional[str],
):
    data_in = {
        "name": "credential_type_1",
        "description": "desc here",
        "inputs": inputs,
        "injectors": injectors,
    }

    response = superuser_client.post(
        f"{api_url_v1}/credential-types/", data=data_in
    )
    assert response.status_code == status_code
    if message and key:
        assert message in response.data[key]


@pytest.mark.django_db
@pytest.mark.parametrize(
    ("inputs", "injectors", "status_code", "key", "message"),
    [
        (
            {
                "fields": [
                    {"id": "name", "label": "Name", "type": "string"},
                    {"id": "age", "label": "Age", "type": "string"},
                ]
            },
            {
                "extra_vars": {
                    "template.filename": "{{ name }}",
                    "age": "{{ age }}",
                },
                "file": {"template.filename": "Name = {{ name }}"},
            },
            status.HTTP_400_BAD_REQUEST,
            "injectors",
            "template.filename already exists",
        ),
        (
            {"fields": [{"id": "name", "label": "Name", "type": "string"}]},
            {
                "extra_vars": {"myname": "{{ name }}"},
                "env": {"myname": "{{ name }}"},
            },
            status.HTTP_400_BAD_REQUEST,
            "injectors",
            "myname already exists",
        ),
        (
            {
                "fields": [
                    {"id": "name", "label": "Name", "type": "string"},
                    {"id": "age", "label": "Age", "type": "string"},
                ]
            },
            {
                "extra_vars": {
                    "name": "{{ name }}",
                    "age": "{{ age }}",
                },
                "file": {"template": "Name = {{ name }}"},
                "env": {
                    "NAME": "{{ name }}",
                    "AGE": "{{ age }}",
                    "FNAME": "{{ eda.filename }}",
                },
            },
            status.HTTP_201_CREATED,
            "",
            "",
        ),
        (
            {
                "fields": [
                    {"id": "name", "label": "Name", "type": "string"},
                    {"id": "age", "label": "Age", "type": "string"},
                ]
            },
            {
                "extra_vars": {
                    "name": "{{ name }}",
                    "age": "{{ age }}",
                },
                "file": {
                    "template.file1": "Name = {{ name }}",
                    "template.file2": "Age = {{ age }}",
                },
                "env": {
                    "NAME": "{{ eda.filename.file1 }}",
                    "AGE": "{{ eda.filename.file2 }}",
                    "FNAME": "X",
                },
            },
            status.HTTP_201_CREATED,
            "",
            "",
        ),
    ],
)
def test_create_credential_type_with_duplicates(
    superuser_client: APIClient,
    inputs: dict,
    injectors: dict,
    status_code: int,
    key: str,
    message: str,
):
    data_in = {
        "name": "credential_type_1",
        "inputs": inputs,
        "injectors": injectors,
    }

    response = superuser_client.post(
        f"{api_url_v1}/credential-types/", data=data_in
    )
    assert response.status_code == status_code
    if message and key:
        assert message in response.data[key][0]


@pytest.mark.django_db
@pytest.mark.parametrize(
    (
        "inputs",
        "metadata",
        "status_code",
        "raise_exception",
        "credential_type_id",
    ),
    [
        (
            {
                "url": "https://www.example.com",
                "api_version": "v2",
                "token": "token123",
            },
            {"secret_path": "secret/foo", "secret_key": "bar"},
            status.HTTP_404_NOT_FOUND,
            False,
            9989,
        ),
        (
            {
                "url": "https://www.example.com",
                "api_version": "v2",
                "token": "token123",
            },
            {"secret_path": "secret/foo", "secret_key": "bar"},
            status.HTTP_202_ACCEPTED,
            False,
            None,
        ),
        (
            {
                "url": "https://www.example.com",
                "api_version": "v2",
                "token": "token123",
            },
            {"secret_path_missing": "secret/foo", "secret_key": "bar"},
            status.HTTP_400_BAD_REQUEST,
            False,
            None,
        ),
        (
            {
                "api_version": "v2",
                "token": "token123",
            },
            {"secret_path": "secret/foo", "secret_key": "bar"},
            status.HTTP_400_BAD_REQUEST,
            False,
            None,
        ),
        (
            {
                "url": "https://www.example.com",
                "api_version": "v2",
                "token": "token123",
            },
            {"secret_path": "secret/foo", "secret_key": "bar"},
            status.HTTP_400_BAD_REQUEST,
            True,
            None,
        ),
        (
            {
                "url": "https://www.example.com",
                "api_version": "v2",
                "token": "token123",
            },
            None,
            status.HTTP_400_BAD_REQUEST,
            True,
            None,
        ),
        (
            None,
            {"secret_path": "secret/foo", "secret_key": "bar"},
            status.HTTP_400_BAD_REQUEST,
            True,
            None,
        ),
        (
            None,
            None,
            status.HTTP_400_BAD_REQUEST,
            True,
            None,
        ),
    ],
)
def test_credential_type_test(
    superuser_client: APIClient,
    default_organization: models.Organization,
    preseed_credential_types,
    inputs: dict,
    metadata: dict,
    status_code: int,
    raise_exception: bool,
    credential_type_id: Optional[int],
):
    hashi_type = models.CredentialType.objects.get(
        name=enums.DefaultCredentialType.HASHICORP_LOOKUP
    )

    data_in = {}
    if inputs:
        data_in["inputs"] = inputs
    if metadata:
        data_in["metadata"] = metadata
    if credential_type_id:
        url = f"{api_url_v1}/credential-types/{credential_type_id}/test/"
    else:
        url = f"{api_url_v1}/credential-types/{hashi_type.id}/test/"

    if raise_exception:
        with patch(
            "aap_eda.api.views.credential_type.run_plugin",
            side_effect=Exception("kaboom"),
        ):
            response = superuser_client.post(url, data=data_in)
            assert response.status_code == status_code
    else:
        with patch(
            "aap_eda.api.views.credential_type.run_plugin", return_value="abc"
        ):
            response = superuser_client.post(url, data=data_in)
            assert response.status_code == status_code


@pytest.mark.django_db
def test_eda_rule_engine_credential_type_exists(
    preseed_credential_types,
):
    """Test that the EDA_RULE_ENGINE credential type is
    created during migration.
    """
    rule_engine_cred_type = models.CredentialType.objects.filter(
        name=enums.DefaultCredentialType.EDA_RULE_ENGINE
    ).first()

    assert rule_engine_cred_type is not None
    assert (
        rule_engine_cred_type.name
        == enums.DefaultCredentialType.EDA_RULE_ENGINE
    )
    assert rule_engine_cred_type.managed is True

    # Verify inputs structure
    inputs = rule_engine_cred_type.inputs
    assert "fields" in inputs
    field_ids = {field["id"] for field in inputs["fields"]}

    # Check key fields are present
    assert "postgres_db_host" in field_ids
    assert "postgres_db_name" in field_ids
    assert "postgres_db_user" in field_ids
    assert "postgres_db_password" in field_ids
    assert "primary_encryption_secret" in field_ids
    assert "secondary_encryption_secret" in field_ids
    assert "aes_salt" in field_ids

    # Verify required fields
    assert "required" in inputs
    assert "postgres_db_host" in inputs["required"]
    assert "postgres_db_name" in inputs["required"]

    # Verify injectors structure
    injectors = rule_engine_cred_type.injectors
    assert "extra_vars" in injectors
    assert "drools_db_host" in injectors["extra_vars"]
    assert "drools_db_name" in injectors["extra_vars"]
    assert "drools_primary_encryption_secret" in injectors["extra_vars"]
    assert "drools_secondary_encryption_secret" in injectors["extra_vars"]


@pytest.mark.django_db
def test_create_eda_rule_engine_credential(
    superuser_client: APIClient,
    preseed_credential_types,
    default_organization: models.Organization,
):
    """Test creating an EDA Rule Engine credential."""
    rule_engine_cred_type = models.CredentialType.objects.get(
        name=enums.DefaultCredentialType.EDA_RULE_ENGINE
    )

    credential_data = {
        "name": "test-rule-engine-credential",
        "credential_type_id": rule_engine_cred_type.id,
        "organization_id": default_organization.id,
        "inputs": {
            "postgres_db_host": "localhost",
            "postgres_db_port": "5432",
            "postgres_db_name": "eda_db",
            "postgres_db_user": "eda_user",
            "postgres_db_password": "eda_password",
            "primary_encryption_secret": "test_primary_secret_12345",
            "secondary_encryption_secret": "test_secondary_secret_12345",
            "postgres_sslmode": "prefer",
            "expired_window_grace_period": "60",
            "deduplication_window_size": "10",
            "overwrite_if_rulebook_changes": True,
        },
    }

    response = superuser_client.post(
        f"{api_url_v1}/eda-credentials/",
        data=credential_data,
    )

    assert response.status_code == status.HTTP_201_CREATED
    assert response.data["name"] == "test-rule-engine-credential"
    assert response.data["credential_type"]["id"] == rule_engine_cred_type.id

    # Verify the credential was created in the database
    credential = models.EdaCredential.objects.get(id=response.data["id"])
    assert credential.name == "test-rule-engine-credential"
    assert credential.credential_type.id == rule_engine_cred_type.id


@pytest.mark.django_db
def test_eda_rule_engine_credential_validates_required_fields(
    superuser_client: APIClient,
    preseed_credential_types,
    default_organization: models.Organization,
):
    """Test that EDA Rule Engine credential validates required fields."""
    rule_engine_cred_type = models.CredentialType.objects.get(
        name=enums.DefaultCredentialType.EDA_RULE_ENGINE
    )

    # Missing required field postgres_db_name
    credential_data = {
        "name": "test-rule-engine-credential",
        "credential_type_id": rule_engine_cred_type.id,
        "organization_id": default_organization.id,
        "inputs": {
            "postgres_db_host": "localhost",
            "postgres_db_user": "eda_user",
            "postgres_db_password": "eda_password",
        },
    }

    response = superuser_client.post(
        f"{api_url_v1}/eda-credentials/",
        data=credential_data,
    )

    assert response.status_code == status.HTTP_400_BAD_REQUEST
    assert "postgres_db_name" in str(response.data)


@pytest.mark.django_db
class TestCredentialTypeValidationPatterns:
    """AAP-87587: pattern/patternDescription injection for JSON sub-keys."""

    @override_settings(ENHANCED_INPUT_VALIDATION_ENABLED=True)
    def test_patterns_present_when_toggle_on(
        self,
        superuser_client: APIClient,
        credential_type: models.CredentialType,
    ):
        response = superuser_client.get(
            f"{api_url_v1}/credential-types/" f"{credential_type.id}/"
        )
        assert response.status_code == status.HTTP_200_OK

        expected_pattern = _build_tier2()
        fields_by_id = {
            field["id"]: field for field in response.data["inputs"]["fields"]
        }

        username_field = fields_by_id["username"]
        assert username_field["pattern"] == expected_pattern
        assert username_field["patternDescription"] == _TIER2_DESC

        # secret fields are excluded
        password_field = fields_by_id["password"]
        assert "pattern" not in password_field
        assert "patternDescription" not in password_field

    @override_settings(ENHANCED_INPUT_VALIDATION_ENABLED=False)
    def test_patterns_absent_when_toggle_off(
        self,
        superuser_client: APIClient,
        credential_type: models.CredentialType,
    ):
        response = superuser_client.get(
            f"{api_url_v1}/credential-types/{credential_type.id}/"
        )
        assert response.status_code == status.HTTP_200_OK

        for field in response.data["inputs"]["fields"]:
            assert "pattern" not in field
            assert "patternDescription" not in field


@pytest.mark.django_db
class TestCredentialTypeOptionsValidationPatterns:
    """EDAMetadata wires DAB's top-level OPTIONS pattern injection.

    EDA overrides DEFAULT_METADATA_CLASS with its own EDAMetadata, so DAB's
    CleanTextMetadata never runs; EDAMetadata.get_field_info() must call
    inject_clean_text_patterns() itself for CleanTextMixin serializers to
    advertise a pattern on OPTIONS, same as any other DAB consumer.
    """

    @override_settings(ENHANCED_INPUT_VALIDATION_ENABLED=True)
    def test_options_includes_pattern_when_toggle_on(
        self, superuser_client: APIClient
    ):
        response = superuser_client.options(f"{api_url_v1}/credential-types/")
        assert response.status_code == status.HTTP_200_OK

        description_field = response.data["actions"]["POST"]["description"]
        assert "pattern" in description_field
        assert "patternDescription" in description_field

    @override_settings(ENHANCED_INPUT_VALIDATION_ENABLED=False)
    def test_options_excludes_pattern_when_toggle_off(
        self, superuser_client: APIClient
    ):
        response = superuser_client.options(f"{api_url_v1}/credential-types/")
        assert response.status_code == status.HTTP_200_OK

        description_field = response.data["actions"]["POST"]["description"]
        assert "pattern" not in description_field
        assert "patternDescription" not in description_field
