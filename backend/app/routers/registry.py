"""Registry management endpoints for AWS Agent Registry integration."""
import logging
from typing import Callable, TypeVar
from typing import Optional

from botocore.exceptions import BotoCoreError, ClientError
from fastapi import APIRouter, Depends, HTTPException, Query, status
from pydantic import BaseModel, Field
from sqlalchemy.orm import Session

from app.db import get_db
from app.dependencies.auth import UserInfo, require_scopes
from app.models.a2a import A2aAgent
from app.models.agent import Agent
from app.models.integration import Integration
from app.models.mcp import McpServer, McpTool
from app.routers.utils import check_resource_group_access, filter_visible_resources
from app.services.registry import get_registry_client
from app.services.redaction import caller_error_detail, public_aws_error

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/api/registry", tags=["registry"])


# ---------------------------------------------------------------------------
# Pydantic models
# ---------------------------------------------------------------------------
MCP_NAMESPACES = ("aws.agentcore", "remote.mcp", "npm", "custom")


class RegistryRecordCreateRequest(BaseModel):
    resource_type: str = Field(..., description="Resource type: 'mcp', 'a2a', 'agent', or 'skill'")
    resource_id: int | None = Field(None, description="ID of the MCP server, A2A agent, or agent (not used for 'skill')")
    namespace: str | None = Field(None, description="Namespace prefix for MCP servers")
    skill_name: str | None = Field(None, description="Skill name (required for resource_type='skill')")
    skill_description: str | None = Field(None, description="Skill description (required for resource_type='skill')")
    skill_license: str | None = Field(None, description="Skill license, e.g. 'MIT' (required for resource_type='skill')")
    skill_version: str | None = Field(None, description="Skill version, e.g. '1.0.0' (required for resource_type='skill')")
    skill_md: str | None = Field(None, description="Full SKILL.md markdown body (required for resource_type='skill')")


class RegistryRecordResponse(BaseModel):
    record_id: str
    name: str
    descriptor_type: str
    status: str
    description: str | None = None
    created_at: str | None = None
    updated_at: str | None = None
    record_version: str | None = None


class RegistryRecordDetailResponse(RegistryRecordResponse):
    descriptors: dict = {}
    status_reason: str | None = None


class SkillDependent(BaseModel):
    agent_id: int
    agent_name: str


class SkillDependentsResponse(BaseModel):
    dependents: list[SkillDependent]


class StatusReasonRequest(BaseModel):
    reason: str = Field(..., min_length=1, max_length=1000, description="Reason for the status change")


class SearchResponse(BaseModel):
    results: list[dict] = []


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------
_AWS_ERROR_STATUS: dict[str, int] = {
    "ValidationException": status.HTTP_400_BAD_REQUEST,
    "ResourceNotFoundException": status.HTTP_404_NOT_FOUND,
    "ConflictException": status.HTTP_409_CONFLICT,
    "AccessDeniedException": status.HTTP_403_FORBIDDEN,
    "ThrottlingException": status.HTTP_429_TOO_MANY_REQUESTS,
    "ServiceQuotaExceededException": status.HTTP_429_TOO_MANY_REQUESTS,
}

T = TypeVar("T")


def _call_registry(fn: Callable[[], T]) -> T:
    """Invoke a RegistryClient call, translating AWS errors into HTTPException
    instead of letting them propagate as an unhandled 500.

    AWS Agent Registry validates payloads server-side (schema compliance,
    dedup-key conflicts, quotas, etc.) and reports failures as botocore
    ClientError with a named error code; without this translation those
    errors crash the request instead of surfacing the actual cause to the user.
    """
    try:
        return fn()
    except ClientError as e:
        error_code, message = public_aws_error(e)
        message = message or error_code
        http_status = _AWS_ERROR_STATUS.get(error_code, status.HTTP_502_BAD_GATEWAY)
        logger.warning("Registry API call failed (%s): %s", error_code, e)
        raise HTTPException(status_code=http_status, detail=message) from e
    except BotoCoreError as e:
        raise HTTPException(
            status_code=status.HTTP_502_BAD_GATEWAY,
            detail=caller_error_detail(e, "Registry API call failed", logger),
        ) from None


def _find_resource_by_record_id(record_id: str, db: Session) -> McpServer | A2aAgent | Agent | None:
    """Look up an McpServer, A2aAgent, or Agent by its registry_record_id."""
    server = db.query(McpServer).filter(McpServer.registry_record_id == record_id).first()
    if server:
        return server
    agent_a2a = db.query(A2aAgent).filter(A2aAgent.registry_record_id == record_id).first()
    if agent_a2a:
        return agent_a2a
    agent = db.query(Agent).filter(Agent.registry_record_id == record_id).first()
    return agent




def _assert_skill_writable(record_id: str, user: UserInfo, db: Session) -> None:
    """Refuse a skill record write unless the caller may write every agent using it.

    The dependents are every agent with a skill integration naming this
    record, including disabled ones: one can be re-enabled without touching the
    record, and it would then fold in whatever the record holds at that point.
    """
    import json as _json

    agent_ids: set[int] = set()
    for integration in db.query(Integration).filter(Integration.integration_type == "skill").all():
        try:
            config = _json.loads(integration.integration_config or "{}")
        except _json.JSONDecodeError:
            continue
        if isinstance(config, dict) and config.get("record_id") == record_id:
            agent_ids.add(integration.agent_id)
    if not agent_ids:
        return
    for agent in db.query(Agent).filter(Agent.id.in_(agent_ids)).all():
        check_resource_group_access(agent, user, resource_label="agent")


def _owned_resource_or_403(record_id: str, user: UserInfo, db: Session):
    """Resolve the Loom resource behind a record_id and authorize the caller.

    Every status transition below stamps `registry_status` on this row, and
    approval is both the deploy gate and the t-user catalog gate — so stamping
    a row is a write to it. `registry:write` alone used to be enough, with no
    loom:group check, letting one group drive another group's resource to
    APPROVED and publish its invoke URL / endpoint into the site-wide
    registry.

    Called *before* the registry API call in each route, not after: the remote
    transition is the side effect that cannot be rolled back, so it must not
    happen for a caller who is going to be refused.

    Returns None when no Loom resource is linked (skill records have none).
    A skill still has owners in effect: every agent that attaches it folds its
    SKILL.md into its system prompt at the next deploy. Writing the record is
    therefore a write to each of those agents, so the caller must have access
    to all of them. Without this, `registry:write` alone let one group plant
    instructions into another group's agent, which the writer could neither
    read nor invoke.
    """
    resource = _find_resource_by_record_id(record_id, db)
    if resource is None:
        _assert_skill_writable(record_id, user, db)
        return None
    label = {
        McpServer: "mcp server", A2aAgent: "a2a agent", Agent: "agent",
    }.get(type(resource), "resource")
    check_resource_group_access(resource, user, resource_label=label)
    return resource



def _to_record_type(descriptor_type: str) -> str:
    """Map Loom's internal descriptor type (MCP/A2A) to the AWS `recordType`
    enum (AGENT/MCP/SKILL/CUSTOM). A2A agent cards are recordType AGENT —
    AWS has no distinct A2A record type.
    """
    return "AGENT" if descriptor_type == "A2A" else descriptor_type


def _to_str(val) -> str:
    """Coerce a value to string — handles datetime objects from boto3."""
    if val is None:
        return ""
    if hasattr(val, "isoformat"):
        return val.isoformat()
    return str(val)


def _from_record_type(record_type: str) -> str:
    """Map the AWS `recordType` enum (AGENT/MCP/SKILL/CUSTOM) back to Loom's
    frontend-facing descriptor_type (A2A/MCP/...), preserving the existing
    API contract for RegistryPage.tsx. Loom only ever creates AGENT- and
    MCP-typed records today, so AGENT always means "A2A" (agent card) here.
    """
    return "A2A" if record_type == "AGENT" else record_type


def _record_to_response(rec: dict) -> RegistryRecordResponse:
    """Map an AWS API record dict to a RegistryRecordResponse."""
    return RegistryRecordResponse(
        record_id=rec.get("recordId", ""),
        name=rec.get("displayName", rec.get("name", "")),
        descriptor_type=_from_record_type(rec.get("recordType", "")),
        status=rec.get("status", ""),
        description=rec.get("description"),
        created_at=_to_str(rec.get("createdAt")),
        updated_at=_to_str(rec.get("updatedAt")),
        record_version=rec.get("recordVersion"),
    )


def _record_to_detail_response(rec: dict) -> RegistryRecordDetailResponse:
    """Map an AWS API record dict to a RegistryRecordDetailResponse."""
    return RegistryRecordDetailResponse(
        record_id=rec.get("recordId", ""),
        name=rec.get("displayName", rec.get("name", "")),
        descriptor_type=_from_record_type(rec.get("recordType", "")),
        status=rec.get("status", ""),
        description=rec.get("description"),
        created_at=_to_str(rec.get("createdAt")),
        updated_at=_to_str(rec.get("updatedAt")),
        descriptors=rec.get("descriptors", {}),
        record_version=rec.get("recordVersion"),
        status_reason=rec.get("statusReason"),
    )


# ---------------------------------------------------------------------------
# Endpoints
# ---------------------------------------------------------------------------
@router.get("/records", response_model=list[RegistryRecordResponse])
def list_records(
    status_filter: str | None = Query(None, alias="status", description="Filter by record status"),
    descriptor_type: str | None = Query(None, description="Filter by descriptor type"),
    user: UserInfo = Depends(require_scopes("registry:read")),
) -> list[RegistryRecordResponse]:
    """List all registry records, optionally filtered by status or descriptor type."""
    client = get_registry_client()
    response = _call_registry(client.list_records)
    records = response.get("registryRecords", [])

    results: list[RegistryRecordResponse] = []
    for rec in records:
        if status_filter and rec.get("status") != status_filter:
            continue
        if descriptor_type and _from_record_type(rec.get("recordType", "")) != descriptor_type:
            continue
        results.append(_record_to_response(rec))
    return results


@router.get("/records/{record_id}", response_model=RegistryRecordDetailResponse)
def get_record(
    record_id: str,
    user: UserInfo = Depends(require_scopes("registry:read")),
) -> RegistryRecordDetailResponse:
    """Get full detail for a single registry record."""
    client = get_registry_client()
    rec = _call_registry(lambda: client.get_record(record_id))
    if not rec:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"Registry record {record_id} not found",
        )
    return _record_to_detail_response(rec)


@router.post("/records", response_model=RegistryRecordDetailResponse, status_code=status.HTTP_201_CREATED)
def create_record(
    request: RegistryRecordCreateRequest,
    user: UserInfo = Depends(require_scopes("registry:write")),
    db: Session = Depends(get_db),
) -> RegistryRecordDetailResponse:
    """Create a registry record from a Loom MCP server or A2A agent."""
    client = get_registry_client()

    if request.resource_type == "mcp":
        ns = request.namespace or "aws.agentcore"
        if ns not in MCP_NAMESPACES:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail=f"namespace must be one of: {', '.join(MCP_NAMESPACES)}",
            )
        server = db.query(McpServer).filter(McpServer.id == request.resource_id).first()
        if server:
            # resource_id is caller-supplied; registry:write must not let one
            # group submit another group's resource into the registry.
            check_resource_group_access(server, user, resource_label="mcp server")
        if not server:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail=f"MCP server with id {request.resource_id} not found",
            )
        tools = db.query(McpTool).filter(McpTool.server_id == server.id).all()
        descriptors = client.build_mcp_descriptors(server, tools, namespace=ns)
        display_name = server.name
        description = server.description
        descriptor_type = "MCP"
        resource = server

    elif request.resource_type == "a2a":
        agent = db.query(A2aAgent).filter(A2aAgent.id == request.resource_id).first()
        if agent:
            check_resource_group_access(agent, user, resource_label="a2a agent")
        if not agent:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail=f"A2A agent with id {request.resource_id} not found",
            )
        descriptors = client.build_a2a_descriptors(agent)
        display_name = agent.name
        description = agent.description
        descriptor_type = "A2A"
        resource = agent

    elif request.resource_type == "agent":
        agent_record = db.query(Agent).filter(Agent.id == request.resource_id).first()
        if agent_record:
            check_resource_group_access(agent_record, user, resource_label="agent")
        if not agent_record:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail=f"Agent with id {request.resource_id} not found",
            )
        descriptors = client.build_agent_descriptors(agent_record)
        display_name = agent_record.name or agent_record.runtime_id
        description = agent_record.description
        descriptor_type = "A2A"
        resource = agent_record

    elif request.resource_type == "skill":
        missing = [
            f for f in ("skill_name", "skill_description", "skill_license", "skill_version", "skill_md")
            if not getattr(request, f)
        ]
        if missing:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail=f"resource_type='skill' requires: {', '.join(missing)}",
            )
        # Skills aren't Loom-owned/deployed resources — there's no DB row to
        # link registry_record_id/registry_status back onto, unlike mcp/a2a/agent.
        descriptors = client.build_skill_descriptors(
            name=request.skill_name,
            description=request.skill_description,
            skill_license=request.skill_license,
            metadata_author=user.username or user.sub,
            metadata_version=request.skill_version,
            skill_md=request.skill_md,
        )
        display_name = request.skill_name
        description = request.skill_description
        descriptor_type = "SKILL"
        resource = None

    else:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="resource_type must be 'mcp', 'a2a', 'agent', or 'skill'",
        )

    # For skills, recordVersion should reflect the skill's own semver (SKILL.md
    # metadata.version), not a placeholder — the detail/list pages display
    # this value verbatim as the skill's version tag.
    rv = request.skill_version if request.resource_type == "skill" and request.skill_version else "1.0"
    result = _call_registry(lambda: client.create_record(
        name=display_name,
        display_name=display_name,
        record_type=_to_record_type(descriptor_type),
        descriptors=descriptors,
        record_version=rv,
        description=description,
    ))

    record_id = result.get("recordId", "")
    if record_id:
        rec = _call_registry(lambda: client.wait_for_record(record_id))
        if resource is not None:
            resource.registry_record_id = record_id
            resource.registry_status = rec.get("status", "DRAFT")
            db.commit()
            db.refresh(resource)
        return _record_to_detail_response(rec)

    return _record_to_detail_response(result)


class RegistryRecordUpdateRequest(BaseModel):
    namespace: str | None = Field(None, description="Namespace prefix for MCP servers")
    skill_name: str | None = Field(None, description="Updated skill name (for SKILL records)")
    skill_description: str | None = Field(None, description="Updated skill description (for SKILL records)")
    skill_license: str | None = Field(None, description="Updated skill license (for SKILL records)")
    skill_version: str | None = Field(None, description="Updated skill version (for SKILL records)")
    skill_md: str | None = Field(None, description="Updated SKILL.md markdown body (for SKILL records)")


def _existing_skill_author(rec: dict) -> str:
    """Pull the original author out of an existing SKILL record's descriptor
    data, so editing a skill never silently reassigns authorship to whoever
    happens to submit the edit."""
    import json as _json
    try:
        data_str = rec.get("descriptors", {}).get("agentSkillsDefinition", {}).get("data", "{}")
        return _json.loads(data_str).get("metadata", {}).get("author", "")
    except (AttributeError, ValueError):
        return ""


@router.put("/records/{record_id}", response_model=RegistryRecordDetailResponse)
def update_record(
    record_id: str,
    request: RegistryRecordUpdateRequest = RegistryRecordUpdateRequest(),
    user: UserInfo = Depends(require_scopes("registry:write")),
    db: Session = Depends(get_db),
) -> RegistryRecordDetailResponse:
    """Update a registry record by re-building descriptors from the linked Loom
    resource (mcp/a2a/agent), or from re-submitted content for a skill, which
    has no linked Loom resource to derive descriptors from."""
    client = get_registry_client()
    # Re-publishes this resource's descriptors into the site-wide registry.
    _owned_resource_or_403(record_id, user, db)

    server = db.query(McpServer).filter(McpServer.registry_record_id == record_id).first()
    if server:
        ns = request.namespace or "aws.agentcore"
        if ns not in MCP_NAMESPACES:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail=f"namespace must be one of: {', '.join(MCP_NAMESPACES)}",
            )
        tools = db.query(McpTool).filter(McpTool.server_id == server.id).all()
        descriptors = client.build_mcp_descriptors(server, tools, namespace=ns)
        display_name = server.name
        description = server.description
    else:
        agent_a2a = db.query(A2aAgent).filter(A2aAgent.registry_record_id == record_id).first()
        if agent_a2a:
            descriptors = client.build_a2a_descriptors(agent_a2a)
            display_name = agent_a2a.name
            description = agent_a2a.description
        else:
            agent = db.query(Agent).filter(Agent.registry_record_id == record_id).first()
            if agent:
                descriptors = client.build_agent_descriptors(agent)
                display_name = agent.name or agent.runtime_id
                description = agent.description
            else:
                existing = _call_registry(lambda: client.get_record(record_id))
                if not existing or _from_record_type(existing.get("recordType", "")) != "SKILL":
                    raise HTTPException(
                        status_code=status.HTTP_404_NOT_FOUND,
                        detail=f"No Loom resource found linked to registry record {record_id}",
                    )
                missing = [
                    f for f in ("skill_name", "skill_description", "skill_license", "skill_version", "skill_md")
                    if not getattr(request, f)
                ]
                if missing:
                    raise HTTPException(
                        status_code=status.HTTP_400_BAD_REQUEST,
                        detail=f"Updating a SKILL record requires: {', '.join(missing)}",
                    )
                author = _existing_skill_author(existing) or (user.username or user.sub)
                descriptors = client.build_skill_descriptors(
                    name=request.skill_name,
                    description=request.skill_description,
                    skill_license=request.skill_license,
                    metadata_author=author,
                    metadata_version=request.skill_version,
                    skill_md=request.skill_md,
                )
                display_name = request.skill_name
                description = request.skill_description

    result = _call_registry(lambda: client.update_record(
        record_id=record_id,
        display_name=display_name,
        descriptors=descriptors,
        record_version=request.skill_version if request.skill_version else "1.0",
        description=description,
    ))
    # UpdateRegistryRecord is asynchronous, like CreateRegistryRecord — wait
    # for the record to leave UPDATING before returning, or the caller (and
    # anyone re-listing shortly after) can observe the transient UPDATING
    # status, which the frontend has no case for and renders as "UNREGISTERED".
    rec = _call_registry(lambda: client.wait_for_record(record_id))
    return _record_to_detail_response(rec) if rec else _record_to_detail_response(result)


@router.post("/records/{record_id}/submit", response_model=RegistryRecordResponse)
def submit_for_approval(
    record_id: str,
    user: UserInfo = Depends(require_scopes("registry:write")),
    db: Session = Depends(get_db),
) -> RegistryRecordResponse:
    """Submit a registry record for approval."""
    client = get_registry_client()
    resource = _owned_resource_or_403(record_id, user, db)
    result = _call_registry(lambda: client.submit_for_approval(record_id))

    if resource:
        resource.registry_status = "PENDING_APPROVAL"
        db.commit()

    return _record_to_response(result) if result else RegistryRecordResponse(
        record_id=record_id, name="", descriptor_type="", status="PENDING_APPROVAL",
    )


@router.post("/records/{record_id}/approve", response_model=RegistryRecordResponse)
def approve_record(
    record_id: str,
    body: StatusReasonRequest,
    user: UserInfo = Depends(require_scopes("registry:write")),
    db: Session = Depends(get_db),
) -> RegistryRecordResponse:
    """Approve a registry record."""
    client = get_registry_client()
    resource = _owned_resource_or_403(record_id, user, db)
    result = _call_registry(lambda: client.approve_record(record_id, reason=body.reason))

    if resource:
        resource.registry_status = "APPROVED"
        db.commit()

    return _record_to_response(result) if result else RegistryRecordResponse(
        record_id=record_id, name="", descriptor_type="", status="APPROVED",
    )


@router.post("/records/{record_id}/reject", response_model=RegistryRecordResponse)
def reject_record(
    record_id: str,
    body: StatusReasonRequest,
    user: UserInfo = Depends(require_scopes("registry:write")),
    db: Session = Depends(get_db),
) -> RegistryRecordResponse:
    """Reject a registry record with a reason."""
    client = get_registry_client()
    resource = _owned_resource_or_403(record_id, user, db)
    result = _call_registry(lambda: client.reject_record(record_id, reason=body.reason))

    if resource:
        resource.registry_status = "REJECTED"
        db.commit()

    return _record_to_response(result) if result else RegistryRecordResponse(
        record_id=record_id, name="", descriptor_type="", status="REJECTED",
    )


@router.delete("/records/{record_id}", response_model=dict)
def delete_record(
    record_id: str,
    user: UserInfo = Depends(require_scopes("registry:write")),
    db: Session = Depends(get_db),
) -> dict:
    """Delete a registry record and clear the Loom resource link."""
    client = get_registry_client()
    resource = _owned_resource_or_403(record_id, user, db)
    _call_registry(lambda: client.delete_record(record_id))

    if resource:
        resource.registry_record_id = None
        resource.registry_status = None
        db.commit()

    return {"deleted": True, "record_id": record_id}


@router.get("/records/{record_id}/dependents", response_model=SkillDependentsResponse)
def get_skill_dependents(
    record_id: str,
    user: UserInfo = Depends(require_scopes("registry:read")),
    db: Session = Depends(get_db),
) -> SkillDependentsResponse:
    """List agents with a 'skill' integration attached to this registry record.

    Skills have no Loom-owned resource row of their own, so this is a reverse
    lookup across every agent's Integration rows — the only place a
    record_id -> agent relationship is recorded for a skill (see
    AttachedSkillsSection.tsx / _get_attached_skill_prompt_text in
    routers/agents.py, issue #61). AWS's registry API has no concept of this
    relationship at all.
    """
    import json as _json

    integrations = db.query(Integration).filter(
        Integration.integration_type == "skill",
        Integration.enabled == True,  # noqa: E712
    ).all()
    agent_ids: list[int] = []
    for integration in integrations:
        try:
            config = _json.loads(integration.integration_config or "{}")
        except _json.JSONDecodeError:
            continue
        if config.get("record_id") == record_id:
            agent_ids.append(integration.agent_id)
    if not agent_ids:
        return SkillDependentsResponse(dependents=[])

    agents = db.query(Agent).filter(Agent.id.in_(agent_ids)).all()
    # A reverse lookup is still a read of other groups' agents: unfiltered, it
    # named every agent using the skill regardless of who asked. Dropped rather
    # than refused, since a dependents list is a listing.
    agents = filter_visible_resources(agents, user, resource_label="agent")
    return SkillDependentsResponse(dependents=[
        SkillDependent(agent_id=a.id, agent_name=a.name or a.runtime_id) for a in agents
    ])


@router.get("/search", response_model=SearchResponse)
def search_records(
    q: str = Query(..., description="Semantic search query"),
    max_results: int = Query(10, description="Maximum number of results"),
    user: UserInfo = Depends(require_scopes("registry:read")),
) -> SearchResponse:
    """Semantic search over registry records."""
    client = get_registry_client()
    result = _call_registry(lambda: client.search_records(query=q, max_results=max_results))
    return SearchResponse(results=result.get("results", []))
