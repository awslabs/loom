"""Usage limit CRUD for controlling per-user/group token and cost limits."""
import json
import logging

from fastapi import APIRouter, Depends, HTTPException, status
from pydantic import BaseModel, Field
from sqlalchemy.orm import Session

from app.db import get_db
from app.dependencies.auth import UserInfo, get_current_user, require_scopes
from app.models.usage_limit import UsageLimit
from app.services.usage_limits import current_usage, threshold_error, throttle_error

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/api/settings", tags=["usage-limits"])

VALID_MEASURES = ("tokens", "budget")
VALID_WINDOWS = ("daily", "weekly", "monthly", "rolling")
VALID_ENFORCEMENTS = ("warn", "throttle", "block")
VALID_SCOPE_TYPES = ("user", "group")
VALID_TARGET_TYPES = ("all", "model", "family")


# ---------------------------------------------------------------------------
# Pydantic models
# ---------------------------------------------------------------------------
class UsageLimitCreateRequest(BaseModel):
    name: str
    scope: dict = Field(..., description='{"type": "user", "username": ...} or {"type": "group", "group": ...}')
    target: dict = Field(default_factory=lambda: {"type": "all"})
    measure: str = Field(..., description="tokens or budget")
    threshold: float
    window: str = Field(default="daily", description="daily, weekly, monthly, or rolling")
    enforcement: str = Field(default="warn", description="warn, throttle or block")
    max_calls: int | None = Field(default=None, description="throttle only: calls allowed per `per` once over the threshold")
    per: str | None = Field(default=None, description="throttle only: minute or hour")
    enabled: bool = Field(default=True)


class UsageLimitUpdateRequest(BaseModel):
    name: str | None = None
    scope: dict | None = None
    target: dict | None = None
    measure: str | None = None
    threshold: float | None = None
    window: str | None = None
    enforcement: str | None = None
    max_calls: int | None = None
    per: str | None = None
    enabled: bool | None = None


MAX_NAME_LENGTH = 128


def _with_usage(limit: UsageLimit, db: Session) -> dict:
    """A limit as the API returns it, with its usage in the current window."""
    return {**limit.to_dict(), "current_usage": current_usage(db, limit)}


def _validate_name(name: str) -> str:
    name = name.strip()
    if not name:
        raise HTTPException(400, "name is required")
    if len(name) > MAX_NAME_LENGTH:
        raise HTTPException(400, f"name must be at most {MAX_NAME_LENGTH} characters")
    return name


def _validate_throttle(enforcement: str, max_calls: int | None, per: str | None) -> None:
    error = throttle_error(enforcement, max_calls, per)
    if error:
        raise HTTPException(400, error)


def _validate_threshold(threshold: float) -> None:
    error = threshold_error(threshold)
    if error:
        raise HTTPException(400, error)


# A malformed scope/target is worse here than in approval_policy's agent_scope:
# there it just means "matches nothing", here it risks a limit silently
# applying to everyone (or no one) depending on how enforcement reads a missing
# key. So unlike approvals.py, we actually validate what's inside the JSON blob,
# not just that it's valid JSON.
def _validate_scope(scope: dict) -> None:
    scope_type = scope.get("type")
    if scope_type not in VALID_SCOPE_TYPES:
        raise HTTPException(400, f"scope.type must be one of {VALID_SCOPE_TYPES}")
    if scope_type == "user" and not (isinstance(scope.get("username"), str) and scope["username"].strip()):
        raise HTTPException(400, "scope.username is required when scope.type is 'user'")
    if scope_type == "group" and not (isinstance(scope.get("group"), str) and scope["group"].strip()):
        raise HTTPException(400, "scope.group is required when scope.type is 'group'")


def _validate_target(target: dict) -> None:
    target_type = target.get("type")
    if target_type not in VALID_TARGET_TYPES:
        raise HTTPException(400, f"target.type must be one of {VALID_TARGET_TYPES}")
    if target_type == "model" and not (isinstance(target.get("model_id"), str) and target["model_id"].strip()):
        raise HTTPException(400, "target.model_id is required when target.type is 'model'")
    if target_type == "family" and not (isinstance(target.get("family"), str) and target["family"].strip()):
        raise HTTPException(400, "target.family is required when target.type is 'family'")


# ---------------------------------------------------------------------------
# Usage Limit CRUD
# ---------------------------------------------------------------------------
@router.post(
    "/usage-limits",
    status_code=status.HTTP_201_CREATED,
    dependencies=[Depends(require_scopes("security:write"))],
)
def create_usage_limit(
    request: UsageLimitCreateRequest,
    db: Session = Depends(get_db),
    user: UserInfo = Depends(get_current_user),
) -> dict:
    # Field-level validation first (cheap, no DB hit), then the name-uniqueness
    # check, which does need a query.
    name = _validate_name(request.name)
    _validate_threshold(request.threshold)
    if request.measure not in VALID_MEASURES:
        raise HTTPException(400, f"measure must be one of {VALID_MEASURES}")
    if request.window not in VALID_WINDOWS:
        raise HTTPException(400, f"window must be one of {VALID_WINDOWS}")
    if request.enforcement not in VALID_ENFORCEMENTS:
        raise HTTPException(400, f"enforcement must be one of {VALID_ENFORCEMENTS}")
    _validate_throttle(request.enforcement, request.max_calls, request.per)
    _validate_scope(request.scope)
    _validate_target(request.target)

    existing = db.query(UsageLimit).filter(UsageLimit.name == name).first()
    if existing:
        raise HTTPException(409, f"Usage limit '{name}' already exists")

    # dicts get serialized to JSON text here; get_scope()/get_target() on the
    # model undo this on the way back out.
    limit = UsageLimit(
        name=name,
        scope=json.dumps(request.scope),
        target=json.dumps(request.target),
        measure=request.measure,
        threshold=request.threshold,
        window=request.window,
        enforcement=request.enforcement,
        max_calls=request.max_calls,
        per=request.per,
        enabled=request.enabled,
    )
    db.add(limit)
    db.commit()
    db.refresh(limit)
    return _with_usage(limit, db)


@router.get(
    "/usage-limits",
    dependencies=[Depends(require_scopes("security:read"))],
)
def list_usage_limits(db: Session = Depends(get_db)) -> list[dict]:
    limits = db.query(UsageLimit).order_by(UsageLimit.name).all()
    return [_with_usage(limit, db) for limit in limits]


@router.get(
    "/usage-limits/{limit_id}",
    dependencies=[Depends(require_scopes("security:read"))],
)
def get_usage_limit(limit_id: int, db: Session = Depends(get_db)) -> dict:
    limit = db.query(UsageLimit).filter(UsageLimit.id == limit_id).first()
    if not limit:
        raise HTTPException(404, "Usage limit not found")
    return _with_usage(limit, db)


@router.put(
    "/usage-limits/{limit_id}",
    dependencies=[Depends(require_scopes("security:write"))],
)
def update_usage_limit(
    limit_id: int,
    request: UsageLimitUpdateRequest,
    db: Session = Depends(get_db),
) -> dict:
    limit = db.query(UsageLimit).filter(UsageLimit.id == limit_id).first()
    if not limit:
        raise HTTPException(404, "Usage limit not found")

    # A limit's name can't change: delete it and create a new one instead.
    # Sending the current name back (a full-object PUT) is fine.
    if request.name is not None and request.name.strip() != limit.name:
        raise HTTPException(400, "A usage limit can't be renamed; delete it and create a new one")

    # PATCH-style partial update — only touch a field if the caller actually
    # sent one. None means "leave this alone", not "clear it".
    if request.scope is not None:
        _validate_scope(request.scope)
        limit.scope = json.dumps(request.scope)
    if request.target is not None:
        _validate_target(request.target)
        limit.target = json.dumps(request.target)
    if request.measure is not None:
        if request.measure not in VALID_MEASURES:
            raise HTTPException(400, f"measure must be one of {VALID_MEASURES}")
        limit.measure = request.measure
    if request.threshold is not None:
        _validate_threshold(request.threshold)
        limit.threshold = request.threshold
    if request.window is not None:
        if request.window not in VALID_WINDOWS:
            raise HTTPException(400, f"window must be one of {VALID_WINDOWS}")
        limit.window = request.window
    if request.enforcement is not None:
        if request.enforcement not in VALID_ENFORCEMENTS:
            raise HTTPException(400, f"enforcement must be one of {VALID_ENFORCEMENTS}")
        limit.enforcement = request.enforcement
    # The throttle fields belong to the enforcement they end up with: a
    # throttle needs both, and moving to warn or block drops stored ones
    # (sending them alongside is an error).
    if limit.enforcement == "throttle":
        max_calls = request.max_calls if request.max_calls is not None else limit.max_calls
        per = request.per if request.per is not None else limit.per
        _validate_throttle("throttle", max_calls, per)
        limit.max_calls, limit.per = max_calls, per
    else:
        _validate_throttle(limit.enforcement, request.max_calls, request.per)
        limit.max_calls, limit.per = None, None
    if request.enabled is not None:
        limit.enabled = request.enabled

    db.commit()
    db.refresh(limit)
    return _with_usage(limit, db)


@router.delete(
    "/usage-limits/{limit_id}",
    status_code=status.HTTP_204_NO_CONTENT,
    dependencies=[Depends(require_scopes("security:write"))],
)
def delete_usage_limit(limit_id: int, db: Session = Depends(get_db)) -> None:
    limit = db.query(UsageLimit).filter(UsageLimit.id == limit_id).first()
    if not limit:
        raise HTTPException(404, "Usage limit not found")
    db.delete(limit)
    db.commit()
