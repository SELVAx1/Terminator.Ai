"""Supabase JWT verification (HS256 + JWKS ES256/RS256 + Auth API fallback)."""

from dataclasses import dataclass
from functools import lru_cache
from uuid import UUID

import jwt
from fastapi import Depends, HTTPException, status
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from jwt import PyJWKClient

from backend.config import Settings, get_settings
from backend.database.client import get_supabase_service_client

bearer_scheme = HTTPBearer(auto_error=False)


@dataclass(frozen=True)
class AuthenticatedUser:
    user_id: UUID
    email: str | None
    role: str


@lru_cache
def _jwks_client(supabase_url: str) -> PyJWKClient:
    jwks_url = f"{supabase_url.rstrip('/')}/auth/v1/.well-known/jwks.json"
    return PyJWKClient(jwks_url, cache_keys=True)


def _decode_asymmetric_jwks(token: str, settings: Settings, alg: str) -> dict | None:
    if (
        not settings.supabase_url
        or settings.supabase_url.startswith("https://your-project")
        or alg not in ("ES256", "RS256")
    ):
        return None
    try:
        signing_key = _jwks_client(settings.supabase_url).get_signing_key_from_jwt(token)
        return jwt.decode(
            token,
            signing_key.key,
            algorithms=[alg],
            audience="authenticated",
        )
    except jwt.ExpiredSignatureError:
        raise
    except (jwt.InvalidTokenError, OSError, RuntimeError, ValueError):
        return None


def _verify_via_supabase_auth(token: str, settings: Settings) -> AuthenticatedUser | None:
    client = get_supabase_service_client(settings)
    if client is None:
        return None
    try:
        resp = client.auth.get_user(token)
        user_obj = getattr(resp, "user", None)
        if user_obj is None or not getattr(user_obj, "id", None):
            return None
        return AuthenticatedUser(
            user_id=UUID(str(user_obj.id)),
            email=getattr(user_obj, "email", None),
            role=str(getattr(user_obj, "role", "authenticated") or "authenticated"),
        )
    except (ValueError, RuntimeError, OSError):
        return None


def decode_supabase_jwt(token: str, settings: Settings) -> AuthenticatedUser:
    """Validate a Supabase JWT (HS256 secret, ES256/RS256 JWKS, or Supabase Auth) and return user."""
    try:
        header = jwt.get_unverified_header(token)
    except jwt.InvalidTokenError as exc:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid authentication token.",
        ) from exc

    alg = str(header.get("alg", "HS256"))
    payload: dict | None = None

    if alg in ("ES256", "RS256"):
        try:
            payload = _decode_asymmetric_jwks(token, settings, alg)
        except jwt.ExpiredSignatureError as exc:
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED,
                detail="Authentication token has expired.",
            ) from exc

    if payload is None and alg.startswith("HS"):
        if not settings.supabase_jwt_secret:
            raise HTTPException(
                status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                detail="Supabase JWT secret is not configured.",
            )
        try:
            payload = jwt.decode(
                token,
                settings.supabase_jwt_secret,
                algorithms=[alg],
                audience="authenticated",
            )
        except jwt.ExpiredSignatureError as exc:
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED,
                detail="Authentication token has expired.",
            ) from exc
        except jwt.InvalidTokenError:
            payload = None

    if payload is None:
        verified = _verify_via_supabase_auth(token, settings)
        if verified is not None:
            return verified
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid authentication token.",
        )

    sub = payload.get("sub")
    if not sub:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Token subject missing.",
        )

    try:
        user_id = UUID(str(sub))
    except ValueError as exc:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid user identifier in token.",
        ) from exc

    return AuthenticatedUser(
        user_id=user_id,
        email=payload.get("email"),
        role=str(payload.get("role", "authenticated")),
    )


async def get_current_user(
    credentials: HTTPAuthorizationCredentials | None = Depends(bearer_scheme),
    settings: Settings = Depends(get_settings),
) -> AuthenticatedUser:
    """FastAPI dependency that enforces authenticated requests."""
    if credentials is None or credentials.scheme.lower() != "bearer":
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Missing bearer token.",
        )
    return decode_supabase_jwt(credentials.credentials, settings)
