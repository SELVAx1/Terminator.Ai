"""Credential Vault endpoints (Guided browser login connect-session, advanced import fallback, one-click delete)."""

import re
import secrets
from datetime import UTC, datetime, timedelta
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Query, status
from fastapi.responses import JSONResponse

from backend.api.deps import (
    get_audit_service,
    get_connect_session_service,
    get_connector_registry,
    get_event_bus,
    get_repository,
    get_session_manager,
    get_token_encryptor,
)
from backend.config import Settings, get_settings
from backend.database.repositories import TerminatorRepository
from backend.integrations.social_media.browser.session_manager import (
    ProfileLockError,
    SessionManager,
)
from backend.integrations.social_media.registry import SocialConnectorRegistry
from backend.schemas.domain import (
    ConnectSessionStartRequest,
    ConnectSessionStartResponse,
    ConnectSessionStatusResponse,
    ExtensionConnectCodeRequest,
    ExtensionConnectCodeResponse,
    ExtensionSessionImportRequest,
    PlatformSlug,
    SessionExportInstructionsRead,
    SessionImportRequest,
    VaultAccountStatusRead,
)
from backend.security.auth import AuthenticatedUser, get_current_user
from backend.security.encryption import TokenEncryptor, sha256_text
from backend.security.vault import (
    SessionImportValidationError,
    VaultConnectionState,
    get_export_instructions,
    get_vault_connection_state,
    list_export_instructions,
)
from backend.services.audit_service import AuditService
from backend.services.connect_session_service import (
    ConnectSessionService,
    InteractiveBrowserUnavailableError,
    SessionHealthProbeError,
    validate_probe_and_store_session,
)
from backend.services.event_bus import CampaignEventBus

router = APIRouter(prefix="/accounts/vault", tags=["credential_vault"])


@router.get("", response_model=list[VaultAccountStatusRead])
async def list_vault_accounts(
    user: AuthenticatedUser = Depends(get_current_user),
    repo: TerminatorRepository = Depends(get_repository),
    encryptor: TokenEncryptor | None = Depends(get_token_encryptor),
):
    rows = repo.list_vault_statuses(user.user_id)
    out: list[VaultAccountStatusRead] = []
    for row in rows:
        state = get_vault_connection_state(
            repo, user.user_id, row.platform_slug, encryptor=encryptor
        )
        error_codes = {
            VaultConnectionState.CORRUPT_CIPHERTEXT: "vault_corrupt_ciphertext",
            VaultConnectionState.PROFILE_MISSING: "vault_profile_missing",
            VaultConnectionState.ENCRYPTION_KEY_MISSING: "vault_encryption_key_missing",
        }
        error_code = error_codes.get(state)
        out.append(row.model_copy(update={"connection_state": state.value, "error_code": error_code}))
    return out


@router.post(
    "/{platform}/connect-session",
    response_model=ConnectSessionStartResponse,
    status_code=status.HTTP_201_CREATED,
)
async def start_connect_session_flow(
    platform: PlatformSlug,
    payload: ConnectSessionStartRequest,
    campaign_id: UUID | None = Query(default=None),
    user: AuthenticatedUser = Depends(get_current_user),
    settings: Settings = Depends(get_settings),
    encryptor: TokenEncryptor | None = Depends(get_token_encryptor),
    session_manager: SessionManager = Depends(get_session_manager),
    connect_svc: ConnectSessionService = Depends(get_connect_session_service),
):
    """Launch a visible isolated browser on the user's 0700 profile at the platform login URL."""
    if not payload.vault_consent_accepted:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Explicit session storage and isolated browser-execution consent is required.",
        )
    if encryptor is None:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="TOKEN_ENCRYPTION_KEY must be configured to encrypt captured sessions.",
        )
    try:
        return await connect_svc.start_flow(
            user_id=user.user_id,
            platform=platform,
            consent_text_version=payload.consent_text_version,
            campaign_id=campaign_id,
            settings=settings,
            session_manager=session_manager,
        )
    except InteractiveBrowserUnavailableError as exc:
        return JSONResponse(
            status_code=status.HTTP_501_NOT_IMPLEMENTED,
            content={
                "detail": str(exc),
                "error_code": exc.error_code.value,
                "fallback_endpoint": exc.fallback_endpoint,
            },
        )
    except ProfileLockError as exc:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=str(exc),
        ) from exc
    except RuntimeError as exc:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail=str(exc),
        ) from exc


@router.get(
    "/{platform}/connect-session/{flow_id}",
    response_model=ConnectSessionStatusResponse,
)
async def get_connect_session_status(
    platform: PlatformSlug,
    flow_id: UUID,
    user: AuthenticatedUser = Depends(get_current_user),
    settings: Settings = Depends(get_settings),
    repo: TerminatorRepository = Depends(get_repository),
    encryptor: TokenEncryptor | None = Depends(get_token_encryptor),
    session_manager: SessionManager = Depends(get_session_manager),
    registry: SocialConnectorRegistry = Depends(get_connector_registry),
    audit: AuditService = Depends(get_audit_service),
    bus: CampaignEventBus = Depends(get_event_bus),
    connect_svc: ConnectSessionService = Depends(get_connect_session_service),
):
    """Poll guided browser login flow status: awaiting_login, challenge_detected, completed, failed, or expired."""
    if encryptor is None:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="TOKEN_ENCRYPTION_KEY must be configured.",
        )
    try:
        return await connect_svc.poll_flow(
            user_id=user.user_id,
            platform=platform,
            flow_id=flow_id,
            settings=settings,
            repo=repo,
            encryptor=encryptor,
            session_manager=session_manager,
            registry=registry,
            audit=audit,
            bus=bus,
        )
    except LookupError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc


@router.delete("/{platform}/connect-session/{flow_id}", status_code=status.HTTP_200_OK)
async def cancel_connect_session_flow(
    platform: PlatformSlug,
    flow_id: UUID,
    user: AuthenticatedUser = Depends(get_current_user),
    session_manager: SessionManager = Depends(get_session_manager),
    connect_svc: ConnectSessionService = Depends(get_connect_session_service),
):
    """Cancel an interactive login flow, closing the browser and wiping the 0700 profile."""
    try:
        return await connect_svc.cancel_flow(
            user_id=user.user_id,
            platform=platform,
            flow_id=flow_id,
            session_manager=session_manager,
        )
    except LookupError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc


@router.get("/export-instructions", response_model=list[SessionExportInstructionsRead])
async def get_all_session_export_instructions(
    _user: AuthenticatedUser = Depends(get_current_user),
):
    return list_export_instructions()


@router.get("/export-instructions/{platform}", response_model=SessionExportInstructionsRead)
async def get_platform_session_export_instructions(
    platform: PlatformSlug,
    _user: AuthenticatedUser = Depends(get_current_user),
):
    return get_export_instructions(platform)


_CONNECT_CODE_TTL_MINUTES = 5
_CODE_CLEAN_RE = re.compile(r"[^A-Z0-9]")


def _generate_extension_code() -> str:
    raw = secrets.token_hex(8).upper()  # 64 bits of entropy, 16 hex chars
    return f"{raw[:4]}-{raw[4:8]}-{raw[8:12]}-{raw[12:16]}"


def _normalize_extension_code(code: str) -> str:
    return _CODE_CLEAN_RE.sub("", code.strip().upper())


@router.post(
    "/{platform}/connect-code",
    response_model=ExtensionConnectCodeResponse,
    status_code=status.HTTP_201_CREATED,
)
async def create_extension_connect_code(
    platform: PlatformSlug,
    payload: ExtensionConnectCodeRequest | None = None,
    campaign_id: UUID | None = Query(default=None),
    user: AuthenticatedUser = Depends(get_current_user),
    repo: TerminatorRepository = Depends(get_repository),
    audit: AuditService = Depends(get_audit_service),
):
    """Issue a short, single-use, 5-minute code scoped to (user_id, platform) for the Chrome extension."""
    req = payload or ExtensionConnectCodeRequest()
    if not req.vault_consent_accepted:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Explicit session storage consent is required to generate a connect code.",
        )
    code = _generate_extension_code()
    code_hash = sha256_text(_normalize_extension_code(code))
    expires_at = datetime.now(UTC) + timedelta(minutes=_CONNECT_CODE_TTL_MINUTES)
    repo.create_extension_connect_code(
        code_hash=code_hash,
        user_id=user.user_id,
        platform_slug=platform,
        expires_at=expires_at,
        consent_text_version=req.consent_text_version,
        campaign_id=campaign_id,
    )
    audit.log_user_action(
        user_id=user.user_id,
        action="vault.extension_code_issued",
        resource_type="extension_connect_code",
        resource_id=user.user_id,
        metadata={"platform": platform.value, "expires_at": expires_at.isoformat()},
    )
    return ExtensionConnectCodeResponse(code=code, platform=platform, expires_at=expires_at)


@router.post(
    "/{platform}/import-from-extension",
    response_model=VaultAccountStatusRead,
    status_code=status.HTTP_201_CREATED,
)
async def import_platform_session_from_extension(
    platform: PlatformSlug,
    payload: ExtensionSessionImportRequest,
    settings: Settings = Depends(get_settings),
    repo: TerminatorRepository = Depends(get_repository),
    encryptor: TokenEncryptor | None = Depends(get_token_encryptor),
    session_manager: SessionManager = Depends(get_session_manager),
    registry: SocialConnectorRegistry = Depends(get_connector_registry),
    audit: AuditService = Depends(get_audit_service),
    bus: CampaignEventBus = Depends(get_event_bus),
):
    """Primary connect path: redeem a single-use code and validate/probe/store cookies from Chrome."""
    if encryptor is None:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="TOKEN_ENCRYPTION_KEY must be configured to encrypt imported sessions.",
        )
    normalized = _normalize_extension_code(payload.code)
    if not normalized:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Invalid connect code. Generate a new code in Terminator's Platform Session Vault.",
        )
    outcome, code_row = repo.consume_extension_connect_code(
        code_hash=sha256_text(normalized),
        platform_slug=platform,
    )
    if outcome != "ok" or code_row is None:
        messages = {
            "not_found": "Invalid connect code. Generate a new code in Terminator's Platform Session Vault.",
            "already_used": "This connect code has already been used. Generate a new code in Terminator.",
            "expired": "This connect code has expired (5-minute limit). Generate a new code in Terminator.",
            "wrong_platform": (
                f"This connect code was issued for a different platform, not {platform.value}."
            ),
        }
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail=messages.get(outcome, "Invalid or unusable connect code."),
        )
    try:
        return await validate_probe_and_store_session(
            platform=platform,
            raw_state=payload.storage_state,
            consent_text_version=str(code_row.get("consent_text_version") or "2026-12-session-v1"),
            campaign_id=code_row.get("campaign_id"),
            user_id=code_row["user_id"],
            settings=settings,
            repo=repo,
            encryptor=encryptor,
            session_manager=session_manager,
            registry=registry,
            audit=audit,
            bus=bus,
            audit_action="vault.session_imported_extension",
            filter_to_allowlist=False,
        )
    except (SessionImportValidationError, SessionHealthProbeError) as exc:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail=str(exc),
        ) from exc


@router.post(
    "/{platform}/import-session",
    response_model=VaultAccountStatusRead,
    status_code=status.HTTP_201_CREATED,
)
async def import_platform_session(
    platform: PlatformSlug,
    payload: SessionImportRequest,
    campaign_id: UUID | None = Query(default=None),
    user: AuthenticatedUser = Depends(get_current_user),
    settings: Settings = Depends(get_settings),
    repo: TerminatorRepository = Depends(get_repository),
    encryptor: TokenEncryptor | None = Depends(get_token_encryptor),
    session_manager: SessionManager = Depends(get_session_manager),
    registry: SocialConnectorRegistry = Depends(get_connector_registry),
    audit: AuditService = Depends(get_audit_service),
    bus: CampaignEventBus = Depends(get_event_bus),
):
    """Advanced fallback: import an exported Playwright storageState JSON into encrypted Vault."""
    if not payload.vault_consent_accepted:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Explicit session storage and browser-execution consent is required.",
        )
    if encryptor is None:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="TOKEN_ENCRYPTION_KEY must be configured to encrypt imported sessions.",
        )
    try:
        return await validate_probe_and_store_session(
            platform=platform,
            raw_state=payload.storage_state,
            consent_text_version=payload.consent_text_version,
            campaign_id=campaign_id,
            user_id=user.user_id,
            settings=settings,
            repo=repo,
            encryptor=encryptor,
            session_manager=session_manager,
            registry=registry,
            audit=audit,
            bus=bus,
            audit_action="vault.session_imported",
            filter_to_allowlist=False,
        )
    except (SessionImportValidationError, SessionHealthProbeError) as exc:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail=str(exc),
        ) from exc


@router.delete("/{platform}", status_code=status.HTTP_200_OK)
async def delete_vault_login_and_profile(
    platform: PlatformSlug,
    user: AuthenticatedUser = Depends(get_current_user),
    repo: TerminatorRepository = Depends(get_repository),
    session_manager: SessionManager = Depends(get_session_manager),
    audit: AuditService = Depends(get_audit_service),
):
    """One-click delete: destroys vault row, session row, consent, and 0700 profile directory."""
    session_manager.destroy_session(user.user_id, platform)
    deleted = repo.delete_vault_login(user.user_id, platform)
    if not deleted:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"No stored session found for {platform.value}.",
        )
    audit.log_user_action(
        user_id=user.user_id,
        action="vault.session_deleted_and_profile_destroyed",
        resource_type="credential_vault",
        metadata={"platform": platform.value},
    )
    return {"status": "deleted", "platform": platform.value, "profile_destroyed": True}
