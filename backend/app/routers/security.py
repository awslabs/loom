"""Security management endpoints for roles and authorizers.

Role handling here is registration only. Loom does not create, modify or
delete IAM roles or policies — the role is provisioned outside Loom by a
platform engineer (see `shared/iac/role.yaml`) and registered here so agents
can reference it and so group entitlement can be checked. Permission requests,
which existed to have Loom apply additional statements to a role, were removed
with that capability.
"""
import json
import re
import logging
import os
from typing import Any

import boto3

from fastapi import APIRouter, Depends, HTTPException, Query, Request, status
from pydantic import BaseModel, Field
from sqlalchemy.orm import Session

from app.db import get_db
from app.dependencies.auth import UserInfo, get_current_user, require_scopes
from app.models.managed_role import ManagedRole
from app.models.authorizer_config import AuthorizerConfig
from app.models.authorizer_credential import AuthorizerCredential
from app.models.agent import Agent
from app.routers.utils import check_resource_group_access, filter_visible_resources, require_group_tag
from app.services.security import get_role_policy_details
from app.services.secrets import store_secret, get_secret, delete_secret, put_secret_value
from app.services.redaction import caller_error_detail

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/api/security", tags=["security"])

DEFAULT_REGION = os.getenv("AWS_REGION", "us-east-1")


def _get_region() -> str:
    return os.getenv("AWS_REGION", DEFAULT_REGION)


def _get_account_id() -> str:
    return os.getenv("AWS_ACCOUNT_ID", "")


def _get_user_group(user: UserInfo) -> str | None:
    """Extract the loom:group value from user's Cognito groups (e.g. 'demo' from 'g-users-demo')."""
    for group in user.groups:
        if group.startswith("g-users-"):
            return group[len("g-users-"):]
    return None


# ---------------------------------------------------------------------------
# Pydantic request/response models
# ---------------------------------------------------------------------------
class CreateRoleRequest(BaseModel):
    """Registers an IAM role that already exists.

    There is no create mode. Loom cannot provision a role, so the ARN of an
    existing one is required.
    """
    role_arn: str = Field(..., description="ARN of an existing IAM role to register")
    role_type: str = Field(default="agent", description="Role type: 'agent' or 'code_interpreter'")
    description: str = Field(default="", description="Role description")
    tags: dict[str, str] | None = Field(None, description="Tags to apply (merged with AWS IAM tags on import)")


class UpdateRoleRequest(BaseModel):
    """Only the description is editable.

    policy_document used to be writable and was applied to the real role via
    PutRolePolicy. Loom no longer writes IAM, and accepting a policy it cannot
    apply would misrepresent the role's actual permissions.
    """
    description: str | None = None


class CreateAuthorizerRequest(BaseModel):
    tags: dict[str, str] | None = Field(None, description="Resource tags from a tag profile; must include loom:group")
    name: str
    authorizer_type: str  # "cognito" or "other"
    pool_id: str | None = None
    discovery_url: str | None = None
    allowed_audience: list[str] = Field(default_factory=list)
    allowed_clients: list[str] = Field(default_factory=list)
    allowed_scopes: list[str] = Field(default_factory=list)
    client_id: str | None = None
    client_secret: str | None = None
    user_client_id: str | None = None
    user_client_secret: str | None = None
    user_redirect_uri: str | None = None


class UpdateAuthorizerRequest(BaseModel):
    name: str | None = None
    authorizer_type: str | None = None
    pool_id: str | None = None
    discovery_url: str | None = None
    allowed_audience: list[str] | None = None
    allowed_clients: list[str] | None = None
    allowed_scopes: list[str] | None = None
    client_id: str | None = None
    client_secret: str | None = None
    user_client_id: str | None = None
    user_client_secret: str | None = None
    user_redirect_uri: str | None = None


class LinkCallbackRequest(BaseModel):
    code: str
    code_verifier: str
    redirect_uri: str


# ---------------------------------------------------------------------------
# Managed Roles
# ---------------------------------------------------------------------------
@router.post("/roles", status_code=status.HTTP_201_CREATED)
def create_role(request: CreateRoleRequest, user: UserInfo = Depends(require_scopes("security:write")), db: Session = Depends(get_db)) -> dict:
    """Create or import a managed role."""
    region = _get_region()
    account_id = _get_account_id()

    if not request.role_arn:
        raise HTTPException(status_code=400, detail="role_arn is required")

    existing = db.query(ManagedRole).filter(ManagedRole.role_arn == request.role_arn).first()
    if existing:
        raise HTTPException(status_code=409, detail="Role ARN already managed")

    role_name = request.role_arn.split("/")[-1]

    # Read-only: records what the role's policy actually is, for display. Loom
    # does not write it back and cannot change it.
    try:
        policy_details = get_role_policy_details(role_name, region)
        policy_doc = {"Version": "2012-10-17", "Statement": policy_details["statements"]}
    except Exception as e:
        logger.warning("Could not fetch policy for %s: %s", role_name, e)
        policy_doc = {}

    tags: dict[str, str] = {}
    try:
        iam_client = boto3.client("iam", region_name=region)
        response = iam_client.list_role_tags(RoleName=role_name)
        for tag in response.get("Tags", []):
            tags[tag["Key"]] = tag["Value"]
    except Exception as e:
        logger.warning("Could not fetch tags for role %s: %s", role_name, e)
    if request.tags:
        tags.update(request.tags)

    role = ManagedRole(
        role_name=role_name,
        role_arn=request.role_arn,
        role_type=request.role_type,
        description=request.description,
        policy_document=json.dumps(policy_doc),
    )
    role.set_tags(require_group_tag(tags, "role", user=user))
    db.add(role)
    db.commit()
    db.refresh(role)
    return role.to_dict()


@router.get("/roles")
def list_roles(user: UserInfo = Depends(get_current_user), db: Session = Depends(get_db)) -> list[dict]:
    """List managed roles. security:read is filtered to the caller's loom:group (super-admins see all); agent:write returns group-filtered roles."""
    if "security:read" in user.scopes:
        from app.routers.utils import filter_visible_resources
        all_roles = db.query(ManagedRole).order_by(ManagedRole.id).all()
        roles = filter_visible_resources(all_roles, user, resource_label="role")
    elif "agent:write" in user.scopes:
        user_group = _get_user_group(user)
        all_roles = db.query(ManagedRole).order_by(ManagedRole.id).all()
        roles = [r for r in all_roles if r.get_tags().get("loom:group") == user_group] if user_group else []
    else:
        raise HTTPException(status_code=403, detail="Missing required scope: security:read or agent:write")
    return [r.to_dict() for r in roles]


@router.get("/roles/{role_id}")
def get_role(role_id: int, user: UserInfo = Depends(require_scopes("security:read")), db: Session = Depends(get_db)) -> dict:
    """Get a managed role with its policy details."""
    role = db.query(ManagedRole).filter(ManagedRole.id == role_id).first()
    if not role:
        raise HTTPException(status_code=404, detail="Role not found")
    check_resource_group_access(role, user, resource_label="role")
    result = role.to_dict()

    # Try to fetch live policy from AWS
    region = _get_region()
    try:
        live_policy = get_role_policy_details(role.role_name, region)
        result["live_policy"] = live_policy
    except Exception:
        result["live_policy"] = None

    return result


@router.put("/roles/{role_id}")
def update_role(role_id: int, request: UpdateRoleRequest, user: UserInfo = Depends(require_scopes("security:write")), db: Session = Depends(get_db)) -> dict:
    """Update a managed role's description and/or policy."""
    role = db.query(ManagedRole).filter(ManagedRole.id == role_id).first()
    if not role:
        raise HTTPException(status_code=404, detail="Role not found")
    check_resource_group_access(role, user, resource_label="role")

    if request.description is not None:
        role.description = request.description

    db.commit()
    db.refresh(role)
    return role.to_dict()


@router.delete("/roles/{role_id}", status_code=status.HTTP_204_NO_CONTENT)
def delete_role(role_id: int, user: UserInfo = Depends(require_scopes("security:write")), db: Session = Depends(get_db)) -> None:
    """Delete a managed role. Refuses if any agent uses it."""
    role = db.query(ManagedRole).filter(ManagedRole.id == role_id).first()
    if not role:
        raise HTTPException(status_code=404, detail="Role not found")
    check_resource_group_access(role, user, resource_label="role")

    # Check if any agent references this role
    agent_using = db.query(Agent).filter(Agent.execution_role_arn == role.role_arn).first()
    if agent_using:
        raise HTTPException(
            status_code=409,
            detail=f"Role is in use by agent '{agent_using.name}' (id={agent_using.id})",
        )

    db.delete(role)
    db.commit()


# ---------------------------------------------------------------------------
# Cognito Pools (discovery)
# ---------------------------------------------------------------------------
@router.get("/cognito-pools")
def list_cognito_pools(user: UserInfo = Depends(require_scopes("security:read"))) -> list[dict]:
    """List available Cognito User Pools in the current region."""
    region = _get_region()
    client = boto3.client("cognito-idp", region_name=region)
    pools: list[dict] = []

    paginator = client.get_paginator("list_user_pools")
    for page in paginator.paginate(MaxResults=60):
        for pool in page.get("UserPools", []):
            pool_id = pool["Id"]
            pool_name = pool["Name"]
            discovery_url = (
                f"https://cognito-idp.{region}.amazonaws.com/{pool_id}"
                "/.well-known/openid-configuration"
            )
            pools.append({
                "pool_id": pool_id,
                "pool_name": pool_name,
                "discovery_url": discovery_url,
            })

    return pools


# ---------------------------------------------------------------------------
# Authorizer Configs
# ---------------------------------------------------------------------------
_UNSAFE_SECRET_SEGMENT = re.compile(r"[^A-Za-z0-9._-]")


def _validate_authorizer_name(name: str) -> None:
    """Authorizer names are display names only; '/' is refused so no name can mimic a path."""
    if not name or not name.strip() or "/" in name:
        raise HTTPException(status_code=422, detail="Authorizer name must be non-empty and can't contain '/'")


def _authorizer_secret_name(auth_id: int, kind: str) -> str:
    """Secrets Manager name for an authorizer secret, keyed on the immutable id.

    These secrets used to live at loom/authorizers/{name}/..., derived from
    the renameable display name. store_secret is create-or-overwrite, so
    renaming an authorizer to another's name (or reusing a name another
    authorizer was renamed away from) overwrote that authorizer's secret. A
    separate prefix keeps the id-keyed names from ever colliding with the old
    name-keyed ones, even for an authorizer named after a number.
    """
    return f"loom/authorizer-secrets/{auth_id}/{kind}"


def _write_authorizer_secret(existing_arn: str | None, auth_id: int, kind: str, value: str, description: str) -> str:
    """Update the authorizer's existing secret in place, or create it at its id-keyed name."""
    region = _get_region()
    if existing_arn:
        return put_secret_value(existing_arn, value, region)
    return store_secret(name=_authorizer_secret_name(auth_id, kind), secret_value=value, region=region, description=description)


@router.post("/authorizers", status_code=status.HTTP_201_CREATED)
def create_authorizer(request: CreateAuthorizerRequest, user: UserInfo = Depends(require_scopes("security:write")), db: Session = Depends(get_db)) -> dict:
    """Create an authorizer configuration."""
    _validate_authorizer_name(request.name)
    existing = db.query(AuthorizerConfig).filter(AuthorizerConfig.name == request.name).first()
    if existing:
        raise HTTPException(status_code=409, detail="Authorizer with this name already exists")

    # Tags from the Cognito User Pool, overlaid with the caller's profile tags
    # (the caller's win, and loom:group is required — see require_group_tag).
    tags: dict[str, str] = {}
    if request.authorizer_type == "cognito" and request.pool_id:
        try:
            region = _get_region()
            cognito_client = boto3.client("cognito-idp", region_name=region)
            pool_info = cognito_client.describe_user_pool(UserPoolId=request.pool_id)
            raw_tags = pool_info.get("UserPool", {}).get("UserPoolTags", {})
            tags = {k: v for k, v in raw_tags.items()}
        except Exception as e:
            logger.warning("Could not fetch tags for Cognito pool %s: %s", request.pool_id, e)
    tags.update(request.tags or {})

    auth = AuthorizerConfig(
        name=request.name,
        authorizer_type=request.authorizer_type,
        pool_id=request.pool_id,
        discovery_url=request.discovery_url,
        allowed_audience=json.dumps(request.allowed_audience),
        allowed_clients=json.dumps(request.allowed_clients),
        allowed_scopes=json.dumps(request.allowed_scopes),
        client_id=request.client_id,
        user_client_id=request.user_client_id,
        user_redirect_uri=request.user_redirect_uri,
    )
    # Group check before anything is written, so a rejected create leaves no secrets behind.
    auth.set_tags(require_group_tag(tags, "authorizer", user=user))
    db.add(auth)
    db.flush()  # assigns auth.id, which keys the secret names
    try:
        if request.client_secret:
            auth.client_secret_arn = _write_authorizer_secret(
                None, auth.id, "client-secret", request.client_secret,
                f"Client secret for Loom authorizer {auth.id}",
            )
        if request.user_client_secret:
            auth.user_client_secret_arn = _write_authorizer_secret(
                None, auth.id, "user-client-secret", request.user_client_secret,
                f"User client secret for Loom authorizer {auth.id}",
            )
    except Exception as e:
        db.rollback()
        raise HTTPException(status_code=502, detail=caller_error_detail(e, "Failed to store client secret", logger))
    db.commit()
    db.refresh(auth)
    return auth.to_dict()


@router.get("/authorizers")
def list_authorizers(user: UserInfo = Depends(get_current_user), db: Session = Depends(get_db)) -> list[dict]:
    """List the authorizer configurations in the caller's groups. Requires security:read, agent:write, or agent:read."""
    if "security:read" not in user.scopes and "agent:write" not in user.scopes and "agent:read" not in user.scopes:
        raise HTTPException(status_code=403, detail="Missing required scope: security:read, agent:write, or agent:read")
    auths = db.query(AuthorizerConfig).order_by(AuthorizerConfig.id).all()
    auths = filter_visible_resources(auths, user, resource_label="authorizer")
    return [a.to_dict() for a in auths]


@router.get("/authorizers/{auth_id}")
def get_authorizer(auth_id: int, user: UserInfo = Depends(require_scopes("security:read")), db: Session = Depends(get_db)) -> dict:
    """Get an authorizer configuration."""
    auth = db.query(AuthorizerConfig).filter(AuthorizerConfig.id == auth_id).first()
    if not auth:
        raise HTTPException(status_code=404, detail="Authorizer not found")
    check_resource_group_access(auth, user, resource_label="authorizer")
    return auth.to_dict()


def _credential_token_path(auth: AuthorizerConfig) -> tuple[str, str | None]:
    """Where this authorizer's M2M credential secrets get sent to mint a token.

    Mirrors the branch in get_credential_token: a Cognito pool in this account
    when there is one, otherwise the token endpoint of the discovery document.
    """
    if auth.authorizer_type == "cognito" and auth.pool_id:
        return ("cognito", auth.pool_id)
    return ("discovery", auth.discovery_url)


def _drop_linking_credentials(auth: AuthorizerConfig, request: "UpdateAuthorizerRequest") -> None:
    """Keep user-linking credentials from following a discovery URL to a new host.

    Linked users' refresh tokens and the user client secret are sent to the
    token endpoint the discovery document names, and the new host is trusted
    as soon as it is saved, so without this a security:write admin could
    repoint the URL and collect them. Same rule as an IdP's issuer change:
    users link again, and a user client secret has to be re-entered unless
    the same request supplies the new one.
    """
    from app.services.authorizer_linking import purge_user_tokens

    region = _get_region()
    try:
        purged = purge_user_tokens(auth.id, region)
        if purged:
            logger.warning(
                "Removed %d linked user token(s) for authorizer %s: discovery_url changed. "
                "Users must link again.", purged, auth.id,
            )
    except Exception as e:
        # Tokens linked from 1.10.6 on are also bound to their discovery URL
        # and refused after a change, so a failed purge leaves only older ones.
        logger.warning("Failed to purge linked user tokens for authorizer %s: %s", auth.id, e)

    if request.user_client_secret is None and auth.user_client_secret_arn:
        delete_secret(auth.user_client_secret_arn, region)
        auth.user_client_secret_arn = None
        logger.warning(
            "Cleared the user client secret for authorizer %s: discovery_url changed. Re-enter it.", auth.id,
        )


def _drop_m2m_credential_secrets(auth: AuthorizerConfig, db: Session) -> None:
    """Clear credential secrets when where they are sent has changed.

    Compared on the whole token path rather than the discovery URL alone, so
    repointing discovery while the type is Cognito and then switching the type
    can't carry the secrets across in two steps.
    """
    region = _get_region()
    creds = db.query(AuthorizerCredential).filter(
        AuthorizerCredential.authorizer_config_id == auth.id,
        AuthorizerCredential.client_secret_arn.isnot(None),
    ).all()
    for cred in creds:
        delete_secret(cred.client_secret_arn, region)
        cred.client_secret_arn = None
    if creds:
        logger.warning(
            "Cleared %d credential secret(s) for authorizer %s: its token endpoint changed. Re-enter them.",
            len(creds), auth.id,
        )


@router.put("/authorizers/{auth_id}")
def update_authorizer(
    auth_id: int, request: UpdateAuthorizerRequest, user: UserInfo = Depends(require_scopes("security:write")), db: Session = Depends(get_db)
) -> dict:
    """Update an authorizer configuration."""
    auth = db.query(AuthorizerConfig).filter(AuthorizerConfig.id == auth_id).first()
    if not auth:
        raise HTTPException(status_code=404, detail="Authorizer not found")
    check_resource_group_access(auth, user, resource_label="authorizer")
    credential_path_before = _credential_token_path(auth)

    if request.name is not None and request.name != auth.name:
        _validate_authorizer_name(request.name)
        taken = db.query(AuthorizerConfig).filter(
            AuthorizerConfig.name == request.name, AuthorizerConfig.id != auth.id,
        ).first()
        if taken:
            raise HTTPException(status_code=409, detail="Authorizer with this name already exists")
        auth.name = request.name
    if request.authorizer_type is not None:
        auth.authorizer_type = request.authorizer_type
    if request.pool_id is not None:
        auth.pool_id = request.pool_id
    discovery_changed = request.discovery_url is not None and request.discovery_url != auth.discovery_url
    if request.discovery_url is not None:
        auth.discovery_url = request.discovery_url
    if request.allowed_audience is not None:
        auth.allowed_audience = json.dumps(request.allowed_audience)
    if request.allowed_clients is not None:
        auth.allowed_clients = json.dumps(request.allowed_clients)
    if request.allowed_scopes is not None:
        auth.allowed_scopes = json.dumps(request.allowed_scopes)
    if request.client_id is not None:
        auth.client_id = request.client_id
    if request.client_secret is not None:
        try:
            auth.client_secret_arn = _write_authorizer_secret(
                auth.client_secret_arn, auth.id, "client-secret", request.client_secret,
                f"Client secret for Loom authorizer {auth.id}",
            )
        except Exception as e:
            raise HTTPException(status_code=502, detail=caller_error_detail(e, "Failed to store client secret", logger))
    if request.user_client_id is not None:
        auth.user_client_id = request.user_client_id
    if request.user_redirect_uri is not None:
        auth.user_redirect_uri = request.user_redirect_uri
    if request.user_client_secret is not None:
        try:
            auth.user_client_secret_arn = _write_authorizer_secret(
                auth.user_client_secret_arn, auth.id, "user-client-secret", request.user_client_secret,
                f"User client secret for Loom authorizer {auth.id}",
            )
        except Exception as e:
            raise HTTPException(status_code=502, detail=caller_error_detail(e, "Failed to store user client secret", logger))

    if discovery_changed:
        _drop_linking_credentials(auth, request)
    if _credential_token_path(auth) != credential_path_before:
        _drop_m2m_credential_secrets(auth, db)

    db.commit()
    db.refresh(auth)
    return auth.to_dict()


@router.delete("/authorizers/{auth_id}", status_code=status.HTTP_204_NO_CONTENT)
def delete_authorizer(auth_id: int, user: UserInfo = Depends(require_scopes("security:write")), db: Session = Depends(get_db)) -> None:
    """Delete an authorizer configuration and its credentials."""
    auth = db.query(AuthorizerConfig).filter(AuthorizerConfig.id == auth_id).first()
    if not auth:
        raise HTTPException(status_code=404, detail="Authorizer not found")
    check_resource_group_access(auth, user, resource_label="authorizer")

    region = _get_region()

    # Clean up secrets for child credentials
    creds = db.query(AuthorizerCredential).filter(
        AuthorizerCredential.authorizer_config_id == auth_id
    ).all()
    for cred in creds:
        if cred.client_secret_arn:
            delete_secret(cred.client_secret_arn, region)

    # Bulk-delete credentials before the parent to satisfy FK constraint
    db.query(AuthorizerCredential).filter(
        AuthorizerCredential.authorizer_config_id == auth_id
    ).delete(synchronize_session="fetch")

    if auth.client_secret_arn:
        delete_secret(auth.client_secret_arn, region)
    if auth.user_client_secret_arn:
        delete_secret(auth.user_client_secret_arn, region)
    try:
        from app.services.authorizer_linking import purge_user_tokens
        purge_user_tokens(auth.id, region)
    except Exception as e:
        logger.warning("Failed to purge linked user tokens for authorizer %s: %s", auth.id, e)

    db.delete(auth)
    db.commit()


# ---------------------------------------------------------------------------
# Authorizer Credentials
# ---------------------------------------------------------------------------
class CreateCredentialRequest(BaseModel):
    label: str
    client_id: str
    client_secret: str | None = None


@router.post("/authorizers/{auth_id}/credentials", status_code=status.HTTP_201_CREATED)
def create_credential(auth_id: int, request: CreateCredentialRequest, user: UserInfo = Depends(require_scopes("security:write")), db: Session = Depends(get_db)) -> dict:
    """Add a client credential to an authorizer configuration."""
    auth = db.query(AuthorizerConfig).filter(AuthorizerConfig.id == auth_id).first()
    if not auth:
        raise HTTPException(status_code=404, detail="Authorizer not found")
    check_resource_group_access(auth, user, resource_label="authorizer")

    client_secret_arn = None
    if request.client_secret:
        region = _get_region()
        secret_name = _authorizer_secret_name(auth.id, f"credentials/{_UNSAFE_SECRET_SEGMENT.sub('-', request.label)}")
        try:
            client_secret_arn = store_secret(
                name=secret_name,
                secret_value=request.client_secret,
                region=region,
                description=f"Client secret for credential '{request.label}' on authorizer '{auth.name}'",
            )
        except Exception as e:
            raise HTTPException(status_code=502, detail=caller_error_detail(e, "Failed to store client secret", logger))

    cred = AuthorizerCredential(
        authorizer_config_id=auth_id,
        label=request.label,
        client_id=request.client_id,
        client_secret_arn=client_secret_arn,
    )
    db.add(cred)
    db.commit()
    db.refresh(cred)
    return cred.to_dict()


@router.get("/authorizers/{auth_id}/credentials")
def list_credentials(auth_id: int, user: UserInfo = Depends(require_scopes("security:read")), db: Session = Depends(get_db)) -> list[dict]:
    """List credentials for an authorizer."""
    auth = db.query(AuthorizerConfig).filter(AuthorizerConfig.id == auth_id).first()
    if not auth:
        raise HTTPException(status_code=404, detail="Authorizer not found")
    check_resource_group_access(auth, user, resource_label="authorizer")
    creds = db.query(AuthorizerCredential).filter(
        AuthorizerCredential.authorizer_config_id == auth_id
    ).order_by(AuthorizerCredential.id).all()
    return [c.to_dict() for c in creds]


@router.delete("/authorizers/{auth_id}/credentials/{cred_id}", status_code=status.HTTP_204_NO_CONTENT)
def delete_credential(auth_id: int, cred_id: int, user: UserInfo = Depends(require_scopes("security:write")), db: Session = Depends(get_db)) -> None:
    """Delete a credential from an authorizer."""
    auth = db.query(AuthorizerConfig).filter(AuthorizerConfig.id == auth_id).first()
    if not auth:
        raise HTTPException(status_code=404, detail="Authorizer not found")
    check_resource_group_access(auth, user, resource_label="authorizer")
    cred = db.query(AuthorizerCredential).filter(
        AuthorizerCredential.id == cred_id,
        AuthorizerCredential.authorizer_config_id == auth_id,
    ).first()
    if not cred:
        raise HTTPException(status_code=404, detail="Credential not found")
    if cred.client_secret_arn:
        region = _get_region()
        delete_secret(cred.client_secret_arn, region)
    db.delete(cred)
    db.commit()


@router.post("/authorizers/{auth_id}/credentials/{cred_id}/token")
def get_credential_token(auth_id: int, cred_id: int, user: UserInfo = Depends(require_scopes("security:write")), db: Session = Depends(get_db)) -> dict:
    """Mint an access token from a stored client credential.

    Gated on security:write, not security:read: this does not read
    configuration, it produces a usable bearer token for a machine identity.
    g-admins-demo holds security:read and not security:write, so under the
    read scope the group documented as "read-only to all pages" could mint a
    credential another admin had configured.
    """
    auth = db.query(AuthorizerConfig).filter(AuthorizerConfig.id == auth_id).first()
    if not auth:
        raise HTTPException(status_code=404, detail="Authorizer not found")
    check_resource_group_access(auth, user, resource_label="authorizer")

    cred = db.query(AuthorizerCredential).filter(
        AuthorizerCredential.id == cred_id,
        AuthorizerCredential.authorizer_config_id == auth_id,
    ).first()
    if not cred:
        raise HTTPException(status_code=404, detail="Credential not found")

    if not cred.client_secret_arn:
        raise HTTPException(status_code=400, detail="Credential has no client secret stored")

    region = _get_region()
    allowed_scopes = json.loads(auth.allowed_scopes) if auth.allowed_scopes else None

    try:
        client_secret = get_secret(cred.client_secret_arn, region)

        if auth.authorizer_type == "cognito" and auth.pool_id:
            from app.services.cognito import get_cognito_token
            token_response = get_cognito_token(
                pool_id=auth.pool_id,
                client_id=cred.client_id,
                client_secret=client_secret,
                scopes=allowed_scopes or None,
            )
        elif auth.discovery_url:
            from app.services.token import get_oauth2_token
            token_response = get_oauth2_token(
                discovery_url=auth.discovery_url,
                client_id=cred.client_id,
                client_secret=client_secret,
                scopes=allowed_scopes or None,
            )
        else:
            raise HTTPException(status_code=400, detail="Authorizer has no Cognito pool or discovery URL configured")

        return {
            "access_token": token_response["access_token"],
            "token_type": token_response.get("token_type", "Bearer"),
            "expires_in": token_response.get("expires_in"),
        }
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=502, detail=caller_error_detail(e, "Failed to get token", logger))


# ---------------------------------------------------------------------------
# Authorizer Linking (per-user cross-IdP token storage)
# ---------------------------------------------------------------------------
@router.get("/authorizers/{auth_id}/link/status")
def get_link_status(auth_id: int, user: UserInfo = Depends(require_scopes("agent:read")), db: Session = Depends(get_db)) -> dict:
    """Check if the current user has linked their account to this authorizer."""
    from app.services.authorizer_linking import check_link_status
    auth = db.query(AuthorizerConfig).filter(AuthorizerConfig.id == auth_id).first()
    if not auth:
        raise HTTPException(status_code=404, detail="Authorizer not found")
    check_resource_group_access(auth, user, resource_label="authorizer")
    linkable = bool(auth.user_client_id and auth.discovery_url)
    if not linkable:
        return {"linked": False, "linkable": False}
    region = _get_region()
    linked = check_link_status(auth_id, user.sub, region)
    return {"linked": linked, "linkable": True}


@router.get("/authorizers/{auth_id}/link/authorize")
def get_link_authorize_url(auth_id: int, request: Request, user: UserInfo = Depends(require_scopes("agent:read")), db: Session = Depends(get_db)) -> dict:
    """Return the authorization URL for the user to link their account via OAuth popup."""
    from app.services.oidc import fetch_discovery, require_https_endpoint
    auth = db.query(AuthorizerConfig).filter(AuthorizerConfig.id == auth_id).first()
    if not auth:
        raise HTTPException(status_code=404, detail="Authorizer not found")
    check_resource_group_access(auth, user, resource_label="authorizer")
    if not auth.user_client_id or not auth.discovery_url:
        raise HTTPException(status_code=400, detail="Authorizer not configured for user linking")

    disc = fetch_discovery(auth.discovery_url)
    origin = request.headers.get("origin") or request.headers.get("referer", "")
    if origin:
        redirect_uri = origin.rstrip("/") + "/oauth/link-callback"
    else:
        redirect_uri = auth.user_redirect_uri or ""

    import secrets, hashlib, base64
    code_verifier = secrets.token_urlsafe(64)
    code_challenge = base64.urlsafe_b64encode(
        hashlib.sha256(code_verifier.encode()).digest()
    ).rstrip(b"=").decode()
    state = secrets.token_urlsafe(32)

    scope = "openid"
    params = {
        "response_type": "code",
        "client_id": auth.user_client_id,
        "redirect_uri": redirect_uri,
        "scope": scope,
        "code_challenge": code_challenge,
        "code_challenge_method": "S256",
        "state": state,
        "prompt": "login",
    }
    import urllib.parse
    # Re-checked here, not just at discovery persist time: an authorizer
    # registered before that check existed can still hold a non-https
    # authorization_endpoint, and this value is about to be handed to the SPA,
    # which assigns it to window.location.href.
    require_https_endpoint("authorization_endpoint", disc["authorization_endpoint"])
    authorize_url = f"{disc['authorization_endpoint']}?{urllib.parse.urlencode(params)}"

    return {
        "authorize_url": authorize_url,
        "code_verifier": code_verifier,
        "state": state,
        "redirect_uri": redirect_uri,
    }


@router.post("/authorizers/{auth_id}/link/callback")
def link_callback(auth_id: int, request: LinkCallbackRequest, user: UserInfo = Depends(require_scopes("agent:read")), db: Session = Depends(get_db)) -> dict:
    """Exchange authorization code for tokens and store the refresh token."""
    from app.services.authorizer_linking import exchange_code_for_tokens, store_user_tokens
    auth = db.query(AuthorizerConfig).filter(AuthorizerConfig.id == auth_id).first()
    if not auth:
        raise HTTPException(status_code=404, detail="Authorizer not found")
    check_resource_group_access(auth, user, resource_label="authorizer")
    if not auth.user_client_id or not auth.discovery_url:
        raise HTTPException(status_code=400, detail="Authorizer not configured for user linking")

    region = _get_region()
    user_client_secret = get_secret(auth.user_client_secret_arn, region) if auth.user_client_secret_arn else None

    try:
        token_response = exchange_code_for_tokens(
            discovery_url=auth.discovery_url,
            user_client_id=auth.user_client_id,
            user_client_secret=user_client_secret,
            code=request.code,
            code_verifier=request.code_verifier,
            redirect_uri=request.redirect_uri,
        )
    except Exception as e:
        raise HTTPException(status_code=502, detail=caller_error_detail(e, "Token exchange failed", logger))

    refresh_token = token_response.get("refresh_token")
    if not refresh_token:
        raise HTTPException(status_code=400, detail="No refresh token received; ensure offline_access scope is granted")

    store_user_tokens(auth_id, user.sub, refresh_token, region, discovery_url=auth.discovery_url)
    return {"linked": True}


@router.delete("/authorizers/{auth_id}/link", status_code=status.HTTP_204_NO_CONTENT)
def delete_link(auth_id: int, user: UserInfo = Depends(require_scopes("agent:read")), db: Session = Depends(get_db)) -> None:
    """Remove the current user's linked tokens for this authorizer."""
    from app.services.authorizer_linking import delete_user_tokens
    auth = db.query(AuthorizerConfig).filter(AuthorizerConfig.id == auth_id).first()
    if not auth:
        raise HTTPException(status_code=404, detail="Authorizer not found")
    check_resource_group_access(auth, user, resource_label="authorizer")
    region = _get_region()
    delete_user_tokens(auth_id, user.sub, region)


# ---------------------------------------------------------------------------
# Permission Requests
# ---------------------------------------------------------------------------


