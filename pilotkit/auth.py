"""Who is asking? Verify an OIDC ID token and map it to a directory user.

The user always comes from the verified token, never from the request body.
Signature checks are PyJWT's job (`pip install ".[server]"`), not ours.
"""
from __future__ import annotations

import json
import os
import time
import urllib.request
from pathlib import Path

import jwt

from .identity import Directory, User

# Asymmetric only. Allowing HS256 here would let anyone sign a token with the public key.
ALGORITHMS = ["RS256", "ES256"]


class AuthError(Exception):
    """`reason` goes to metrics. The caller only ever sees a generic 401 or 403."""

    def __init__(self, status: int, reason: str):
        super().__init__(reason)
        self.status = status
        self.reason = reason


class KeysUnavailable(Exception):
    """The identity provider's keys can't be fetched: our outage, not a bad token."""


class TokenVerifier:
    def __init__(self, issuer: str, audience: str, key_for):
        self.issuer = issuer
        self.audience = audience
        self.key_for = key_for   # token -> public key

    @classmethod
    def from_issuer(cls, issuer: str, audience: str, jwks_url: str | None = None) -> "TokenVerifier":
        if not jwks_url:
            url = issuer.rstrip("/") + "/.well-known/openid-configuration"
            with urllib.request.urlopen(url, timeout=10) as resp:
                jwks_url = json.loads(resp.read())["jwks_uri"]
        client = jwt.PyJWKClient(jwks_url, cache_keys=True, lifespan=3600, timeout=10)
        return cls(issuer, audience, lambda token: client.get_signing_key_from_jwt(token).key)

    def user(self, header: str | None, directory: Directory) -> User:
        scheme, _, token = (header or "").partition(" ")
        if scheme.lower() != "bearer" or not token:
            raise AuthError(401, "missing_token")
        try:
            claims = jwt.decode(
                token, self.key_for(token), algorithms=ALGORITHMS, audience=self.audience,
                issuer=self.issuer, leeway=30, options={"require": ["exp", "iat", "iss", "aud", "sub"]},
            )
        except jwt.PyJWKClientConnectionError as e:
            raise KeysUnavailable(str(e)) from e
        except jwt.ExpiredSignatureError as e:
            raise AuthError(401, "expired_token") from e
        except jwt.PyJWTError as e:
            raise AuthError(401, "invalid_token") from e
        # Some providers let people type in any email. Only a verified one can be
        # matched to the directory, and a missing claim counts as unverified.
        if claims.get("email_verified") is not True:
            raise AuthError(403, "email_not_verified")
        user = directory.by_email(claims.get("email"))
        if user is None:
            raise AuthError(403, "not_in_directory")
        return user


class DevIssuer:
    """Stand-in identity provider for trying the service on one machine."""

    ISSUER = "http://localhost/pilotkit-dev"
    AUDIENCE = "pilotkit-dev"

    def __init__(self, key_path: Path):
        from cryptography.hazmat.primitives import serialization as ser
        from cryptography.hazmat.primitives.asymmetric import rsa
        if not key_path.exists():
            key_path.parent.mkdir(parents=True, exist_ok=True)
            key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
            fd = os.open(key_path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
            with os.fdopen(fd, "wb") as f:
                f.write(key.private_bytes(ser.Encoding.PEM, ser.PrivateFormat.PKCS8, ser.NoEncryption()))
        self.key = ser.load_pem_private_key(key_path.read_bytes(), password=None)

    def verifier(self) -> TokenVerifier:
        public = self.key.public_key()
        return TokenVerifier(self.ISSUER, self.AUDIENCE, lambda _token: public)

    def token(self, email: str, lifetime: int = 3600, **overrides) -> str:
        now = int(time.time())
        claims = {"iss": self.ISSUER, "aud": self.AUDIENCE, "sub": email, "email": email,
                  "email_verified": True, "iat": now, "exp": now + lifetime, **overrides}
        return jwt.encode(claims, self.key, algorithm="RS256")
