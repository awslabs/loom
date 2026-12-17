"""Per-user authorizer linking: store, resolve, and manage user tokens in Secrets Manager."""

import base64
import json
import logging
import time
from typing import Any

from app.services.secrets import store_secret, get_secret, delete_secret
from app.services.net_guard import get_trusted_oauth_hosts, is_trusted_oauth_host, safe_post
from app.services.oidc import fetch_discovery
from app.services.redaction import CallerSafeValueError

logger = logging.getLogger(__name__)

# In-memory cache for resolved access tokens: (auth_id, user_sub) -> (token, expiry)
_token_cache: dict[tuple[int, str], tuple[str, float]] = {}


def _secret_name(auth_id: int, user_sub: str) -> str:
    return f"loom/authorizers/{auth_id}/user-tokens/{user_sub}"


def check_link_status(auth_id: int, user_sub: str, region: str) -> bool:
    try:
        get_secret(_secret_name(auth_id, user_sub), region)
        return True
    except Exception:
        return False


def store_user_tokens(
    auth_id: int, user_sub: str, refresh_token: str, region: str, discovery_url: str | None = None,
) -> str:
    payload: dict[str, str] = {
        "refresh_token": refresh_token,
        "linked_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
    }
    # The refresh token was issued by the IdP behind this discovery URL and is
    # only ever sent back there. resolve_access_token refuses it once the
    # authorizer points somewhere else.
    if discovery_url:
        payload["discovery_url"] = discovery_url
    return store_secret(
        name=_secret_name(auth_id, user_sub),
        secret_value=json.dumps(payload),
        region=region,
        description=f"User tokens for authorizer {auth_id}, user {user_sub}",
    )


def delete_user_tokens(auth_id: int, user_sub: str, region: str) -> None:
    delete_secret(_secret_name(auth_id, user_sub), region)
    _token_cache.pop((auth_id, user_sub), None)


def purge_user_tokens(auth_id: int, region: str) -> int:
    """Delete every user's linked tokens for an authorizer; return how many.

    Called when the authorizer's discovery URL changes or it is deleted. Linked
    refresh tokens are only valid at the IdP that issued them, and the new
    discovery host becomes trusted the moment it is saved (it is itself a
    configured authorizer), so the trusted-host check can't stop them being
    sent to it. Users link again against the new IdP.
    """
    import boto3

    prefix = f"loom/authorizers/{auth_id}/user-tokens/"
    client = boto3.client("secretsmanager", region_name=region)
    names: list[str] = []
    for page in client.get_paginator("list_secrets").paginate(
        Filters=[{"Key": "name", "Values": [prefix]}],
    ):
        # The name filter is a prefix match on word boundaries, so check the
        # exact prefix rather than risk authorizer 1 matching authorizer 12.
        names.extend(s["Name"] for s in page.get("SecretList", []) if s["Name"].startswith(prefix))
    for name in names:
        delete_secret(name, region)
    for key in [k for k in _token_cache if k[0] == auth_id]:
        _token_cache.pop(key, None)
    return len(names)


def resolve_access_token(
    auth_id: int,
    user_sub: str,
    region: str,
    discovery_url: str,
    user_client_id: str,
    user_client_secret: str | None = None,
) -> str | None:
    now = time.time()
    cached = _token_cache.get((auth_id, user_sub))
    if cached and cached[1] > now:
        return cached[0]

    try:
        secret_name = _secret_name(auth_id, user_sub)
        # Was logging the full secret path at INFO on every lookup, which put
        # a credential-shaped string plus the user's subject identifier into
        # the log on a hot path. The failure branch below already reports
        # auth and user, so nothing diagnostic is lost.
        logger.debug("Looking up the linked token for authorizer %s", auth_id)
        raw = get_secret(secret_name, region)
        payload = json.loads(raw)
        refresh_token = payload["refresh_token"]
    except Exception as e:
        logger.warning("No linked token found for auth=%s user=%s: %s", auth_id, user_sub, e)
        return None

    linked_discovery = payload.get("discovery_url")
    if linked_discovery and linked_discovery != discovery_url:
        logger.warning(
            "Refusing the linked token for auth=%s user=%s: it was issued under a different "
            "discovery URL. The user has to link again.", auth_id, user_sub,
        )
        return None

    try:
        disc = fetch_discovery(discovery_url)
        token_url = disc["token_endpoint"]

        if not is_trusted_oauth_host(token_url, get_trusted_oauth_hosts()):
            raise CallerSafeValueError(
                f"Refusing to send refresh token to untrusted token endpoint {token_url!r} "
                "(host is not a configured identity provider or authorizer)"
            )

        body_params = {
            "grant_type": "refresh_token",
            "refresh_token": refresh_token,
            "client_id": user_client_id,
        }
        headers: dict[str, str] = {
            "Content-Type": "application/x-www-form-urlencoded",
        }
        if user_client_secret:
            credentials = base64.b64encode(
                f"{user_client_id}:{user_client_secret}".encode()
            ).decode()
            headers["Authorization"] = f"Basic {credentials}"
        resp = safe_post(token_url, data=body_params, headers=headers, timeout=10)
        resp.raise_for_status()
        result: dict[str, Any] = resp.json()

        access_token = result["access_token"]
        expires_in = int(result.get("expires_in", 3600))
        _token_cache[(auth_id, user_sub)] = (access_token, now + expires_in - 60)

        if "refresh_token" in result and result["refresh_token"] != refresh_token:
            store_user_tokens(auth_id, user_sub, result["refresh_token"], region)

        return access_token
    except Exception as e:
        logger.warning("Failed to resolve access token for auth=%s user=%s: %s", auth_id, user_sub, e)
        return None


def exchange_code_for_tokens(
    discovery_url: str,
    user_client_id: str,
    user_client_secret: str | None,
    code: str,
    code_verifier: str,
    redirect_uri: str,
) -> dict[str, Any]:
    disc = fetch_discovery(discovery_url)
    token_url = disc["token_endpoint"]

    if not is_trusted_oauth_host(token_url, get_trusted_oauth_hosts()):
        raise CallerSafeValueError(
            f"Refusing to send authorization code to untrusted token endpoint {token_url!r} "
            "(host is not a configured identity provider or authorizer)"
        )

    body_params = {
        "grant_type": "authorization_code",
        "code": code,
        "redirect_uri": redirect_uri,
        "code_verifier": code_verifier,
        "client_id": user_client_id,
    }
    headers: dict[str, str] = {
        "Content-Type": "application/x-www-form-urlencoded",
    }
    if user_client_secret:
        credentials = base64.b64encode(
            f"{user_client_id}:{user_client_secret}".encode()
        ).decode()
        headers["Authorization"] = f"Basic {credentials}"
    resp = safe_post(token_url, data=body_params, headers=headers, timeout=10)
    resp.raise_for_status()
    return resp.json()
