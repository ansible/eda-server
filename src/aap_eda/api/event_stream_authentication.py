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
"""Module providing all event stream authentication types."""

import base64
import hashlib
import hmac
import logging
from abc import ABC, abstractmethod
from binascii import unhexlify
from dataclasses import dataclass
from functools import partial
from typing import Optional

import ecdsa
import jwt
import requests
from ecdsa.util import sigdecode_der
from jwt import PyJWKClient, decode as jwt_decode
from rest_framework import status
from rest_framework.exceptions import AuthenticationFailed

from aap_eda.core.enums import SignatureEncodingType
from aap_eda.core.utils.credentials import validate_x509_subject_match
from aap_eda.core.utils.crypto import timing_safe_compare

logger = logging.getLogger(__name__)
DEFAULT_TIMEOUT = 30


class EventStreamAuthentication(ABC):
    """Base class for EventStream Authentication."""

    @abstractmethod
    def authenticate(self, body: Optional[bytes]):
        """Implement the authenticate maethod with body."""


@dataclass
class HMACAuthentication(EventStreamAuthentication):
    """HMAC Parameters."""

    signature: str
    hash_algorithm: str
    secret: str
    signature_prefix: str = ""
    signature_encoding: str = SignatureEncodingType.BASE64

    def authenticate(self, body: bytes):
        """Validate HMAC."""
        hash_object = hmac.new(
            self.secret,
            msg=body,
            digestmod=self.hash_algorithm or "sha256",
        )

        if self.signature_encoding == SignatureEncodingType.HEX:
            expected_signature = (
                self.signature_prefix + hash_object.hexdigest()
            )
        elif self.signature_encoding == SignatureEncodingType.BASE64:
            expected_signature = (
                self.signature_prefix
                + base64.b64encode(hash_object.digest()).decode()
            )
        else:
            message = (
                f"Invalid signature encoding {self.signature_encoding}. "
                "Should be either base64 or hex"
            )
            logger.warning(message)
            raise AuthenticationFailed(message)

        if not timing_safe_compare(expected_signature, self.signature):
            message = "Signature mismatch, check your payload and secret"
            logger.warning(message)
            raise AuthenticationFailed(message)


@dataclass
class TokenAuthentication(EventStreamAuthentication):
    """Token Authentication."""

    token: str
    value: str

    def authenticate(self, _body=None):
        """Handle Token authentication."""
        if not timing_safe_compare(self.token, _token_sans_bearer(self.value)):
            message = "Token mismatch, check your token"
            logger.warning(message)
            raise AuthenticationFailed(message)


@dataclass
class MTLSAuthentication(EventStreamAuthentication):
    """mTLS Authentication."""

    subject: str
    value: str

    def authenticate(self, _body=None):
        """Handle mTLS authentication."""
        if self.subject and not self.validate_subject(
            self.subject, self.value
        ):
            # Log details internally but don't leak in response
            logger.warning(
                f"Subject validation failed: {self.value} "
                f"does not match {self.subject}"
            )
            raise AuthenticationFailed("Authentication failed")

    def validate_subject(self, expected: str, actual: str) -> bool:
        """Validate that actual subject matches expected subject pattern.

        Uses shared X.509 standard-compliant DN parsing for attribute-level
        matching. Supports wildcards and is order-independent per X.509
        standards.

        Args:
            expected: Official subject pattern (may contain * wildcards)
            actual: Input subject from user

        Returns:
            bool: True if actual matches expected pattern, False otherwise
        """
        return validate_x509_subject_match(expected, actual)


@dataclass
class BasicAuthentication(EventStreamAuthentication):
    """Basic Authentication."""

    password: str
    username: str
    authorization: str

    def authenticate(self, _body=None):
        """Handle Basic authentication."""
        auth_str = self.authorization
        if self.authorization.startswith("Basic"):
            auth_str = self.authorization.split("Basic ")[1]

        user_pass = "%s:%s" % (self.username, self.password)
        b64_value = base64.b64encode(user_pass.encode()).decode()
        if not timing_safe_compare(auth_str, b64_value):
            message = "Credential mismatch"
            logger.warning(message)
            raise AuthenticationFailed(message)


@dataclass
class Oauth2JwtAuthentication(EventStreamAuthentication):
    """OAuth2 JWT Authentication."""

    jwks_url: str
    audience: str
    access_token: str
    required_claims: Optional[dict] = None

    def authenticate(self, _body=None):
        """Handle OAuth2 JWT authentication."""
        if not jwt.algorithms.has_crypto:
            message = (
                "No crypto support for JWT, "
                "please install the cryptography dependency"
            )
            logger.error(message)
            raise AuthenticationFailed(message)

        try:
            token = _token_sans_bearer(self.access_token)
            jwks_client = PyJWKClient(
                self.jwks_url, cache_jwk_set=True, lifespan=360
            )
            options = {
                "verify_signature": True,
                "verify_exp": True,
                "verify_nbf": True,
                "verify_iat": True,
                "verify_aud": False,
            }

            if bool(self.audience):
                options["verify_aud"] = True

            signing_key = jwks_client.get_signing_key_from_jwt(token)
            claims = jwt_decode(
                token,
                signing_key.key,
                algorithms=["RS256"],
                audience=self.audience,
                options=options,
            )
        except jwt.exceptions.PyJWTError as err:
            message = f"JWT error: {err}"
            logger.warning(message)
            raise AuthenticationFailed(message) from err

        if self.required_claims:
            _validate_required_claims(self.required_claims, claims)


def _validate_required_claims(required: dict, claims: dict) -> None:
    """Check that the decoded JWT claims satisfy the required claims.

    Every required claim is checked and all failures are reported
    together, so a sender can fix them all at once.
    """
    failures = _required_claim_failures(required, claims)
    if failures:
        message = "; ".join(failures)
        logger.warning(message)
        raise AuthenticationFailed(message)


def _required_claim_failures(
    required: dict, claims: dict, prefix: str = ""
) -> list[str]:
    """Return a message for each required claim the token fails.

    Matching rules:
      * Scalars must be equal.
      * If the token claim is a list it must contain the required
        value, or every required value when a list is required.
      * Nested objects are matched recursively.

    Claim values are deliberately left out of error messages.
    """
    failures = []
    for name, expected in required.items():
        path = f"{prefix}{name}"
        if not isinstance(claims, dict) or name not in claims:
            failures.append(f"JWT is missing required claim '{path}'")
            continue

        actual = claims[name]
        if isinstance(expected, dict) and isinstance(actual, dict):
            failures.extend(
                _required_claim_failures(expected, actual, f"{path}.")
            )
        elif isinstance(expected, dict) or not _claim_value_matches(
            expected, actual
        ):
            failures.append(
                f"JWT claim '{path}' does not match the required value"
            )
    return failures


def _claim_value_matches(expected, actual) -> bool:
    if isinstance(actual, list):
        wanted = expected if isinstance(expected, list) else [expected]
        return all(
            any(_strict_equal(item, value) for value in actual)
            for item in wanted
        )
    if isinstance(expected, list):
        # A scalar claim can't contain several required values
        return len(expected) == 1 and _strict_equal(expected[0], actual)
    return _strict_equal(expected, actual)


def _strict_equal(expected, actual) -> bool:
    """Deep equality that never treats booleans as equal to integers.

    Python's ``==`` considers True == 1 and False == 0, including inside
    dicts and lists, so containers are compared element by element.
    """
    if isinstance(expected, bool) or isinstance(actual, bool):
        return expected is actual
    if isinstance(expected, dict) or isinstance(actual, dict):
        return (
            isinstance(expected, dict)
            and isinstance(actual, dict)
            and expected.keys() == actual.keys()
            and all(_strict_equal(expected[k], actual[k]) for k in expected)
        )
    if isinstance(expected, list) or isinstance(actual, list):
        return (
            isinstance(expected, list)
            and isinstance(actual, list)
            and len(expected) == len(actual)
            and all(map(_strict_equal, expected, actual))
        )
    return expected == actual


@dataclass
class Oauth2Authentication(EventStreamAuthentication):
    """OAuth2 Authentication."""

    introspection_url: str
    token: str
    client_id: str
    client_secret: str

    def authenticate(self, _body=None):
        """Handle OAuth2 authentication."""
        data = {
            "token": _token_sans_bearer(self.token),
            "token_type_hint": "access_token",
        }
        auth = (self.client_id, self.client_secret)
        # For keycloak this data is not in JSON format
        # instead of www-url-encoded
        response = requests.post(
            self.introspection_url,
            data=data,
            auth=auth,
            timeout=DEFAULT_TIMEOUT,
        )
        if response.status_code != status.HTTP_200_OK:
            message = (
                f"Introspection Error {response.status_code} {response.text}"
            )
            logger.warning(message)
            raise AuthenticationFailed(message)

        response_data = response.json()
        if not response_data.get("active", False):
            message = "User is not active"
            logger.warning(message)
            raise AuthenticationFailed(message)


@dataclass
class EcdsaAuthentication(EventStreamAuthentication):
    """ECDSA Authentication."""

    public_key: str
    signature: str
    content_prefix: str
    hash_algorithm: str
    signature_encoding: str = SignatureEncodingType.BASE64

    def authenticate(self, body):
        """Handle ECDSA authentication."""
        public_key = ecdsa.VerifyingKey.from_pem(self.public_key.encode())

        if self.signature_encoding == SignatureEncodingType.HEX:
            decoded_signature = unhexlify(self.signature)
        elif self.signature_encoding == SignatureEncodingType.BASE64:
            decoded_signature = base64.b64decode(self.signature)
        else:
            message = (
                f"Invalid format {self.signature_encoding} "
                "should be either base64 or hex"
            )
            logger.warning(message)
            raise AuthenticationFailed(message)

        message_bytes = bytearray()
        if self.content_prefix:
            message_bytes.extend(self.content_prefix.encode())

        message_bytes.extend(body)
        try:
            if not public_key.verify(
                decoded_signature,
                bytes(message_bytes),
                partial(hashlib.new, self.hash_algorithm),
                sigdecode=sigdecode_der,
            ):
                error = "ECDSA signature does not match"
                logger.warning(error)
                raise AuthenticationFailed(error)
        except ecdsa.keys.BadSignatureError as exc:
            error = "ECDSA signature does not match"
            logger.warning(error)
            raise AuthenticationFailed(error) from exc


def _token_sans_bearer(token: str) -> str:
    if token.startswith("Bearer"):
        return token.split("Bearer ")[1]
    return token
