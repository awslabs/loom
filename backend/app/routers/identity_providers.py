"""Identity Provider management endpoints."""
import json
import logging
import os

from fastapi import APIRouter, Depends, HTTPException, status
from pydantic import BaseModel, Field
from sqlalchemy.orm import Session

from app.db import get_db
from app.dependencies.auth import UserInfo, derive_scopes, require_scopes, invalidate_idp_cache
from app.models.identity_provider import IdentityProvider
from app.services.oidc import fetch_discovery, OIDCDiscoveryError
from app.services.redaction import caller_error_detail, public_error_message
from app.services.secrets import store_secret, delete_secret

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/api/settings/identity-providers", tags=["identity-providers"])


def _get_region() -> str:
    return os.getenv("AWS_REGION", "us-east-1")


# ---------------------------------------------------------------------------
# Pydantic models
# ---------------------------------------------------------------------------

class CreateIdPRequest(BaseModel):
    name: str
    provider_type: str = Field(..., description="cognito, entra_id, okta, auth0, generic_oidc")
    issuer_url: str
    client_id: str
    client_secret: str | None = None
    client_type: str = Field("public", description="'public' (PKCE only) or 'confidential' (backend proxies code exchange with secret)")
    scopes: str | None = None
    audience: str | None = None
    group_claim_path: str | None = Field(None, description="JWT claim for groups, e.g. 'groups', 'cognito:groups', 'roles'")
    group_mappings: dict[str, list[str]] | None = Field(None, description="Map external groups to Loom groups")
    status: str = "active"


class UpdateIdPRequest(BaseModel):
    name: str | None = None
    provider_type: str | None = None
    issuer_url: str | None = None
    client_id: str | None = None
    client_secret: str | None = None
    client_type: str | None = None
    scopes: str | None = None
    audience: str | None = None
    group_claim_path: str | None = None
    group_mappings: dict[str, list[str]] | None = None
    status: str | None = None


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def _run_discovery(idp: IdentityProvider) -> None:
    """Fetch OIDC discovery and update cached fields on the model."""
    try:
        disc = fetch_discovery(idp.issuer_url)
        idp.jwks_uri = disc["jwks_uri"]
        idp.authorization_endpoint = disc["authorization_endpoint"]
        idp.token_endpoint = disc["token_endpoint"]
        idp.discovery_scopes = json.dumps(disc.get("scopes_supported", []))
    except OIDCDiscoveryError:
        raise
    except Exception as e:
        # Raised by a malformed document (a JSON array, a non-string endpoint).
        # The message reaches the caller of create/update/refresh, so it says
        # what kind of problem it was; the exception itself goes to the log.
        logger.warning("OIDC discovery for %s failed unexpectedly: %r", idp.issuer_url, e, exc_info=e)
        raise OIDCDiscoveryError("The discovery document is malformed") from None


def _assert_group_mappings_within_caller_scopes(group_mappings: dict[str, list[str]], caller: UserInfo) -> None:
    """Reject an IdP group-mapping table that would grant scopes the caller doesn't have.

    IdP writes need admin:write, which only g-admins-super holds today, so
    this is defense in depth: should that scope ever be granted to another
    group, an admin who can configure an IdP's external->internal group
    mapping could otherwise map an attacker-controlled external group name
    to a reserved group like g-admins-super
    and self-escalate to full admin:write on next login through that IdP.
    Applying the same "no delegation beyond what you hold" rule the rest of
    the scope model uses closes this for every target group, not just the
    reserved ones, since e.g. mapping to g-admins-mcp would equally grant
    mcp:write the caller doesn't have.

    Scopes are only half of what a group name confers: t-admin and
    g-admins-<x> / g-users-<x> also decide which loom:group tags the user
    can reach (caller_group_tags), and most of those names are not in
    GROUP_SCOPES, so derive_scopes() sees nothing to compare. A
    security:write admin could map their external group to
    [t-admin, g-admins-security, g-admins-test] and reach the test group's
    authorizers and credentials. So, unless the caller is a super-admin
    (member of g-admins-super), every target must also be a group the caller
    already holds, compared verbatim so case/whitespace variants are not
    laundered. The exemption keys on group membership rather than the
    admin:write scope: IdP writes already require admin:write, so a scope
    exemption would switch this check off for every caller who can reach it.
    t-user is the one exception: it grants no scopes and no loom:group, and
    only narrows the UI and listings, so mapping it delegates nothing.
    """
    target_groups = {g for mapped in group_mappings.values() for g in mapped}
    if not target_groups:
        return
    granted = derive_scopes(list(target_groups))
    excess = granted - caller.scopes
    if excess:
        raise HTTPException(
            status_code=403,
            detail=(
                "Group mapping would grant scopes you don't have: "
                f"{', '.join(sorted(excess))}"
            ),
        )
    if "g-admins-super" in caller.groups:
        return
    unheld = target_groups - set(caller.groups) - {"t-user"}
    if unheld:
        raise HTTPException(
            status_code=403,
            detail=(
                "Group mapping names groups you are not a member of: "
                f"{', '.join(sorted(unheld))}"
            ),
        )


def _enforce_single_active(db: Session, new_idp_id: int | None, new_status: str) -> None:
    """If setting an IdP to active, deactivate all others."""
    if new_status != "active":
        return
    query = db.query(IdentityProvider).filter(IdentityProvider.status == "active")
    if new_idp_id is not None:
        query = query.filter(IdentityProvider.id != new_idp_id)
    for other in query.all():
        other.status = "inactive"


# ---------------------------------------------------------------------------
# CRUD endpoints
#
# Writes need admin:write rather than security:write. The active IdP is the
# login provider for the whole platform: the unauthenticated /api/auth/config
# sends every user, super-admins included, to its authorization_endpoint, so
# whoever can create, activate, repoint or delete one can phish or lock out
# every account. That makes it a platform-global setting like the rest of
# routers/settings.py. g-admins-security (security:write, no admin:write) can
# still read providers. The discovery routes follow the write scope.
# ---------------------------------------------------------------------------

@router.post("", status_code=status.HTTP_201_CREATED)
def create_identity_provider(
    request: CreateIdPRequest,
    user: UserInfo = Depends(require_scopes("admin:write")),
    db: Session = Depends(get_db),
) -> dict:
    existing = db.query(IdentityProvider).filter(IdentityProvider.name == request.name).first()
    if existing:
        raise HTTPException(status_code=409, detail="Identity provider with this name already exists")

    # Gate on "is not None", matching what actually gets persisted below, so
    # the guard provably covers every value that can reach the database. A
    # truthiness check left {} unasserted, which mattered because the login
    # path used to treat an empty table as "trust the IdP's own group names".
    if request.group_mappings is not None:
        _assert_group_mappings_within_caller_scopes(request.group_mappings, user)

    client_secret_arn = None
    if request.client_secret:
        region = _get_region()
        secret_name = f"loom/identity-providers/{request.name}/client-secret"
        try:
            client_secret_arn = store_secret(
                name=secret_name,
                secret_value=request.client_secret,
                region=region,
                description=f"Client secret for IdP '{request.name}'",
            )
        except Exception as e:
            raise HTTPException(
                status_code=502, detail=caller_error_detail(e, "Failed to store client secret", logger)
            ) from None

    idp = IdentityProvider(
        name=request.name,
        provider_type=request.provider_type,
        issuer_url=request.issuer_url,
        client_id=request.client_id,
        client_secret_arn=client_secret_arn,
        client_type=request.client_type,
        scopes=request.scopes,
        audience=request.audience,
        group_claim_path=request.group_claim_path,
        status=request.status,
    )
    if request.group_mappings:
        idp.set_group_mappings(request.group_mappings)

    # Run OIDC discovery to populate cached fields
    try:
        _run_discovery(idp)
    except OIDCDiscoveryError as e:
        raise HTTPException(status_code=422, detail=public_error_message(e)) from None

    _enforce_single_active(db, None, idp.status)

    db.add(idp)
    db.commit()
    db.refresh(idp)
    invalidate_idp_cache()
    return idp.to_dict()


@router.get("")
def list_identity_providers(
    user: UserInfo = Depends(require_scopes("security:read")),
    db: Session = Depends(get_db),
) -> list[dict]:
    idps = db.query(IdentityProvider).order_by(IdentityProvider.id).all()
    return [idp.to_dict() for idp in idps]


@router.get("/{idp_id}")
def get_identity_provider(
    idp_id: int,
    user: UserInfo = Depends(require_scopes("security:read")),
    db: Session = Depends(get_db),
) -> dict:
    idp = db.query(IdentityProvider).filter(IdentityProvider.id == idp_id).first()
    if not idp:
        raise HTTPException(status_code=404, detail="Identity provider not found")
    return idp.to_dict()


@router.put("/{idp_id}")
def update_identity_provider(
    idp_id: int,
    request: UpdateIdPRequest,
    user: UserInfo = Depends(require_scopes("admin:write")),
    db: Session = Depends(get_db),
) -> dict:
    idp = db.query(IdentityProvider).filter(IdentityProvider.id == idp_id).first()
    if not idp:
        raise HTTPException(status_code=404, detail="Identity provider not found")

    # See create_identity_provider: gated on "is not None" to match the persist
    # condition below, so no settable value skips the guard.
    if request.group_mappings is not None:
        _assert_group_mappings_within_caller_scopes(request.group_mappings, user)

    issuer_changed = request.issuer_url is not None and request.issuer_url != idp.issuer_url
    # Changing the issuer rebinds who the stored mappings apply to: a token
    # from the new issuer gets whatever groups the table names. So does
    # changing the accepted audience/client_id, the claim read as groups, or
    # provider_type (entra_id rewrites the expected issuer), and so does
    # activating the IdP, since only the active one is consulted at login. A
    # caller who only sends those fields keeps the stored mappings, which may
    # grant g-admins-super, so the check above (new mappings only) let a
    # security:write admin point a super-admin mapping at an issuer, audience
    # or claim they control. The effective table is checked instead, whether
    # it comes from this request or from the row.
    binding_changed = issuer_changed or (
        request.status == "active" and idp.status != "active"
    ) or any(
        getattr(request, field) is not None and getattr(request, field) != getattr(idp, field)
        for field in ("provider_type", "client_id", "audience", "group_claim_path")
    )
    if binding_changed:
        effective_mappings = (
            request.group_mappings if request.group_mappings is not None
            else idp.get_group_mappings()
        )
        _assert_group_mappings_within_caller_scopes(effective_mappings, user)

    rerun_discovery = False
    for field in ("name", "provider_type", "issuer_url", "client_id", "client_type", "scopes", "audience", "group_claim_path", "status"):
        value = getattr(request, field)
        if value is not None:
            if field == "issuer_url" and value != idp.issuer_url:
                rerun_discovery = True
            setattr(idp, field, value)

    if issuer_changed and request.client_secret is None and idp.client_secret_arn:
        # The client secret was issued by the old IdP. /api/auth/token (no
        # auth) posts it to whatever token_endpoint discovery returns for the
        # new issuer, so it must not follow the move — the same rule as an MCP
        # server's credentials on an endpoint_url change. Sending the new
        # secret in the same request is how to move an IdP in one call.
        try:
            delete_secret(idp.client_secret_arn, _get_region())
        except Exception as e:
            logger.warning("Failed to delete the client secret for IdP %s on issuer change: %s", idp.id, e)
        idp.client_secret_arn = None
        logger.warning(
            "Cleared the client secret for IdP %s: issuer_url changed. Re-enter it for the new issuer.",
            idp.id,
        )

    if request.client_secret is not None:
        region = _get_region()
        secret_name = f"loom/identity-providers/{idp.name}/client-secret"
        try:
            client_secret_arn = store_secret(
                name=secret_name,
                secret_value=request.client_secret,
                region=region,
                description=f"Client secret for IdP '{idp.name}'",
            )
            idp.client_secret_arn = client_secret_arn
        except Exception as e:
            raise HTTPException(
                status_code=502, detail=caller_error_detail(e, "Failed to store client secret", logger)
            ) from None

    if request.group_mappings is not None:
        idp.set_group_mappings(request.group_mappings)

    if rerun_discovery:
        try:
            _run_discovery(idp)
        except OIDCDiscoveryError as e:
            raise HTTPException(status_code=422, detail=public_error_message(e)) from None

    if request.status is not None:
        _enforce_single_active(db, idp.id, request.status)

    db.commit()
    db.refresh(idp)
    invalidate_idp_cache()
    return idp.to_dict()


@router.delete("/{idp_id}", status_code=status.HTTP_204_NO_CONTENT)
def delete_identity_provider(
    idp_id: int,
    user: UserInfo = Depends(require_scopes("admin:write")),
    db: Session = Depends(get_db),
) -> None:
    idp = db.query(IdentityProvider).filter(IdentityProvider.id == idp_id).first()
    if not idp:
        raise HTTPException(status_code=404, detail="Identity provider not found")

    if idp.client_secret_arn:
        region = _get_region()
        delete_secret(idp.client_secret_arn, region)

    db.delete(idp)
    db.commit()
    invalidate_idp_cache()


# ---------------------------------------------------------------------------
# Discovery
# ---------------------------------------------------------------------------

@router.get("/{idp_id}/discover")
def discover_identity_provider(
    idp_id: int,
    user: UserInfo = Depends(require_scopes("admin:write")),
    db: Session = Depends(get_db),
) -> dict:
    """Re-fetch OIDC discovery metadata for an IdP."""
    idp = db.query(IdentityProvider).filter(IdentityProvider.id == idp_id).first()
    if not idp:
        raise HTTPException(status_code=404, detail="Identity provider not found")

    try:
        _run_discovery(idp)
    except OIDCDiscoveryError as e:
        raise HTTPException(status_code=422, detail=public_error_message(e)) from None

    db.commit()
    db.refresh(idp)
    invalidate_idp_cache()
    return idp.to_dict()


@router.post("/test-discovery")
def test_discovery(
    body: dict,
    user: UserInfo = Depends(require_scopes("admin:write")),
) -> dict:
    """Test OIDC discovery for a given issuer URL without saving anything."""
    issuer_url = body.get("issuer_url", "")
    if not issuer_url:
        raise HTTPException(status_code=400, detail="issuer_url is required")

    try:
        result = fetch_discovery(issuer_url)
        return {"status": "ok", **result}
    except OIDCDiscoveryError as e:
        return {"status": "error", "detail": public_error_message(e)}
