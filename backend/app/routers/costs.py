"""Cost dashboard endpoints for aggregated cost data."""
import json
import logging
from datetime import datetime, timedelta
from typing import Any
from fastapi import APIRouter, Depends, HTTPException, Query
from sqlalchemy import func
from sqlalchemy.orm import Session

from app.db import get_db
from app.dependencies.auth import UserInfo, get_current_user, require_scopes
from app.routers.utils import filter_visible_resources, visible_agent_ids
from app.models.agent import Agent
from app.models.invocation import Invocation
from app.models.session import InvocationSession
from app.routers.agents import AGENTCORE_RUNTIME_PRICING
from app.models.memory import Memory
from app.services.cost_breakdown import (
    DIMENSIONS,
    SELF_DIMENSIONS,
    SUM_COLUMNS,
    BreakdownFilters,
    cost_breakdown,
    derive_costs,
    empty_sums,
    resolve_scope,
    visible_idp_group,
)
from app.services.cloudwatch import (
    get_memory_log_events,
    get_usage_log_events_by_time,
    parse_memory_log_events,
    parse_usage_events,
)

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/api/dashboard", tags=["costs"])

_ZERO_COSTS: dict[str, Any] = {
    "total_invocations": 0,
    "total_input_tokens": 0,
    "total_output_tokens": 0,
    "total_cache_read_input_tokens": 0,
    "total_cache_write_input_tokens": 0,
    "total_estimated_cost": 0.0,
    "total_compute_cpu_cost": 0.0,
    "total_compute_memory_cost": 0.0,
    "total_idle_cpu_cost": 0.0,
    "total_idle_memory_cost": 0.0,
    "total_stm_cost": 0.0,
    "total_ltm_cost": 0.0,
}


def _agents_in_cost_scope(
    db: Session,
    user: UserInfo,
    agents: list[Agent],
    group: str | None,
) -> tuple[list[Agent], str | None]:
    """Narrow a cost query to the caller's own groups, then to ?group=.

    ``visible_agent_ids`` returns None for a super-admin (unrestricted) and
    otherwise the agents whose loom:group the caller administers or belongs to —
    the same rule every other read route applies, rather than a second
    hand-rolled copy of the group logic.
    """
    visible = visible_agent_ids(db, user)
    if visible is not None:
        allowed = set(visible)
        agents = [a for a in agents if a.id in allowed]

    if group:
        agents = [a for a in agents if a.get_tags().get("loom:group") == group]
    elif visible is not None:
        # Display hint only: the first group the caller can actually see.
        tags = [a.get_tags().get("loom:group") for a in agents]
        group = next((t for t in tags if t), None)
    return agents, group


@router.get("/costs")
def get_cost_dashboard(
    group: str | None = Query(None, description="Filter by loom:group tag"),
    days: int = Query(30, description="Number of days to aggregate (0 = all time)"),
    user: UserInfo = Depends(require_scopes("costs:read")),
    db: Session = Depends(get_db),
) -> dict[str, Any]:
    """Aggregate cost data across agents, optionally filtered by group tag."""
    # Build agent query
    agents = db.query(Agent).all()

    # Restrict to the agents this caller may see, then let ?group= narrow
    # *within* that. The two used to be alternatives: supplying ?group= skipped
    # the caller's own restriction entirely, so any costs:read holder could read
    # another group's spend by naming it, and a group-scoped t-admin saw every
    # group by default.
    agents, group = _agents_in_cost_scope(db, user, agents, group)

    agent_ids = [a.id for a in agents]

    if not agent_ids:
        return {"group": group, "days": days, **_ZERO_COSTS, "agents": []}

    # Build invocation query with time filter
    inv_query = db.query(Invocation).join(
        InvocationSession, Invocation.session_id == InvocationSession.session_id
    ).filter(InvocationSession.agent_id.in_(agent_ids))

    if days > 0:
        cutoff = datetime.utcnow() - timedelta(days=days)
        inv_query = inv_query.filter(Invocation.created_at >= cutoff)

    # Apply I/O wait discount at view time (DB stores raw CPU cost)
    from app.routers.settings import get_cpu_io_wait_discount
    from app.routers.invocations import compute_live_status, _backfill_idle_costs
    io_discount = get_cpu_io_wait_discount(db)
    cpu_factor = 1.0 - io_discount

    # Recompute idle costs for all sessions in scope (uses current pricing defaults)
    sessions_in_scope = db.query(InvocationSession).filter(
        InvocationSession.agent_id.in_(agent_ids)
    ).all()
    for sess in sessions_in_scope:
        live_status = compute_live_status(sess, db)
        _backfill_idle_costs(sess, live_status, db)

    # Aggregate per agent
    agent_costs: list[dict[str, Any]] = []
    totals = {k: 0 if isinstance(v, int) else 0.0 for k, v in _ZERO_COSTS.items()}

    for agent in agents:
        q = inv_query.filter(InvocationSession.agent_id == agent.id)

        inv_count = q.count()

        # Include agents even if they have zero invocations (show $0 costs).
        # The cost math is shared with the breakdown endpoint (derive_costs) so
        # the two views always agree.
        sums = empty_sums()
        if inv_count:
            sums["invocations"] = inv_count
            for name, column in SUM_COLUMNS.items():
                sums[name] = q.with_entities(func.sum(column)).scalar() or 0
        derived = derive_costs(sums, cpu_factor, AGENTCORE_RUNTIME_PRICING)

        entry: dict[str, Any] = {
            "agent_id": agent.id,
            "agent_name": agent.name,
            "model_id": None,
            **{k: derived[k] for k in _ZERO_COSTS},
            "avg_cost_per_invocation": derived["avg_cost_per_invocation"],
        }

        # Extract model_id from config entries
        config_map = {e.key: e.value for e in agent.config_entries}
        config_json_str = config_map.get("AGENT_CONFIG_JSON", "")
        if config_json_str:
            try:
                config = json.loads(config_json_str)
                entry["model_id"] = config.get("model_id")
            except (json.JSONDecodeError, TypeError):
                pass

        agent_costs.append(entry)

        for key in _ZERO_COSTS:
            totals[key] += derived[key]

    # Round float totals
    for k, v in totals.items():
        if isinstance(v, float):
            totals[k] = round(v, 6)

    return {
        "group": group,
        "days": days,
        **totals,
        "agents": sorted(agent_costs, key=lambda x: (
            x["total_estimated_cost"]
            + x["total_compute_cpu_cost"]
            + x["total_compute_memory_cost"] + x["total_idle_memory_cost"]
            + x["total_stm_cost"] + x["total_ltm_cost"]
        ), reverse=True),
    }


MAX_FILTER_VALUES = 100
MAX_FILTER_VALUE_LENGTH = 256
# Own-usage requests refresh idle costs for the caller's sessions in range,
# so the range is bounded for them.
MAX_SELF_DAYS = 90


@router.get("/costs/breakdown")
def get_cost_breakdown(
    dimension: str = Query("agent", description="agent, user, idp_group, agent_group or day"),
    days: int = Query(30, ge=0, le=3650, description="Number of days to aggregate (0 = all time)"),
    agent_id: list[int] = Query(default_factory=list, description="Only these agents"),
    user_id: list[str] = Query(default_factory=list, description="Only these users ('' = unattributed)"),
    idp_group: list[str] = Query(default_factory=list, description="Only sessions in these IdP groups"),
    agent_group: list[str] = Query(default_factory=list, description="Only agents with these loom:group tags"),
    user: UserInfo = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> dict[str, Any]:
    """Cost broken down by one dimension, over any combination of filters (issue #21).

    Callers with costs:read see the agents they can see (every agent for a
    super-admin); IdP groups they aren't in are shown as "Other groups".
    Everyone else sees only their own usage, by agent or by day, and the
    user and group filters don't apply to them.
    """
    if dimension not in DIMENSIONS:
        raise HTTPException(422, f"dimension must be one of {', '.join(DIMENSIONS)}")
    for name, values in (("agent_id", agent_id), ("user_id", user_id),
                         ("idp_group", idp_group), ("agent_group", agent_group)):
        if len(values) > MAX_FILTER_VALUES:
            raise HTTPException(422, f"At most {MAX_FILTER_VALUES} {name} values")
        if any(len(str(v)) > MAX_FILTER_VALUE_LENGTH for v in values):
            raise HTTPException(422, f"Each {name} value must be at most {MAX_FILTER_VALUE_LENGTH} characters")

    scope = resolve_scope(db, user, visible_agent_ids(db, user) if "costs:read" in user.scopes else None)
    if scope.kind == "self":
        # Only callers who can invoke agents have usage of their own.
        if "invoke" not in user.scopes:
            raise HTTPException(403, "Viewing costs requires the costs:read or invoke scope")
        if dimension not in SELF_DIMENSIONS:
            raise HTTPException(403, "Viewing costs by user or group requires the costs:read scope")
        if not 1 <= days <= MAX_SELF_DAYS:
            raise HTTPException(422, f"days must be between 1 and {MAX_SELF_DAYS} for your own usage")
        user_id, idp_group, agent_group = [], [], []

    if scope.group_tags is not None:
        hidden = [g for g in idp_group if not visible_idp_group(g, scope)]
        if hidden:
            # Filtering by a group you can't see would reveal whether it exists.
            raise HTTPException(403, f"You can't filter by IdP group {hidden[0]!r}")

    from app.routers.settings import get_cpu_io_wait_discount
    cpu_factor = 1.0 - get_cpu_io_wait_discount(db)

    if scope.kind == "self":
        # The cost dashboard refreshes idle costs for the sessions it shows;
        # nobody loads it for one user's own view, so refresh theirs here.
        from app.routers.invocations import compute_live_status, _backfill_idle_costs
        own = db.query(InvocationSession).filter(
            InvocationSession.user_id == scope.self_user,
            InvocationSession.created_at >= datetime.utcnow() - timedelta(days=days),
        )
        for sess in (own.all() if scope.self_user else []):
            _backfill_idle_costs(sess, compute_live_status(sess, db), db)

    filters = BreakdownFilters(agent_ids=agent_id, users=user_id, idp_groups=idp_group,
                               agent_groups=agent_group, days=days)
    return cost_breakdown(db, scope, dimension, filters, cpu_factor, AGENTCORE_RUNTIME_PRICING)


# ---------------------------------------------------------------------------
# On-demand cost actuals from USAGE_LOGS
# ---------------------------------------------------------------------------


@router.post("/costs/actuals")
def pull_cost_actuals(
    group: str | None = Query(None, description="Filter by loom:group tag"),
    days: int = Query(30, description="Number of days to query (0 = all time)"),
    user: UserInfo = Depends(require_scopes("costs:read")),
    db: Session = Depends(get_db),
) -> dict[str, Any]:
    """Pull all usage log events from CloudWatch for agents in scope.

    Queries the ``BedrockAgentCoreRuntime_UsageLogs`` stream for each
    agent runtime and returns every event with computed costs.  Filtering
    and matching to invocations is left to the caller.

    Does NOT update stored costs — this is a read-only view.
    """
    # Find agents in scope
    agents = db.query(Agent).all()

    # Restrict to the agents this caller may see, then let ?group= narrow
    # *within* that. The two used to be alternatives: supplying ?group= skipped
    # the caller's own restriction entirely, so any costs:read holder could read
    # another group's spend by naming it, and a group-scoped t-admin saw every
    # group by default.
    agents, group = _agents_in_cost_scope(db, user, agents, group)

    if not agents:
        return {"group": group, "days": days, "agents": [], "summary": {"total_events": 0}}

    # Determine time window
    if days > 0:
        cutoff = datetime.utcnow() - timedelta(days=days)
        start_ms = int(cutoff.timestamp() * 1000)
    else:
        start_ms = 0
    end_ms = int(datetime.utcnow().timestamp() * 1000)

    # I/O wait discount for display
    from app.routers.settings import get_cpu_io_wait_discount
    io_discount = get_cpu_io_wait_discount(db)
    cpu_factor = 1.0 - io_discount

    # Group agents by (runtime_id, region) to deduplicate queries
    runtime_to_agents: dict[tuple[str, str], list[Agent]] = {}
    for agent in agents:
        if not agent.runtime_id:
            continue
        key = (agent.runtime_id, agent.region)
        runtime_to_agents.setdefault(key, []).append(agent)

    agent_results: list[dict[str, Any]] = []
    total_events = 0

    for (runtime_id, region), agent_list in runtime_to_agents.items():
        log_group = f"/aws/vendedlogs/bedrock-agentcore/runtimes/{runtime_id}"
        logger.info("[cost_actuals] Querying %s (stream=BedrockAgentCoreRuntime_UsageLogs) start=%s end=%s",
                     log_group, start_ms, end_ms)

        try:
            raw_events = get_usage_log_events_by_time(
                runtime_id=runtime_id, region=region,
                start_time_ms=start_ms, end_time_ms=end_ms,
            )
        except Exception as e:
            logger.warning("Failed to get USAGE_LOGS for runtime %s: %s", runtime_id, e)
            continue

        logger.info("[cost_actuals] Got %d raw events for runtime %s", len(raw_events), runtime_id)
        usage_events = parse_usage_events(raw_events)
        logger.info("[cost_actuals] Parsed %d usage events for runtime %s", len(usage_events), runtime_id)
        if not usage_events:
            continue

        total_events += len(usage_events)

        # Aggregate by (agent_name, session_id) — include all events for the
        # runtime within the time window.  USAGE_LOGS session IDs may differ
        # from Loom's runtimeSessionId, so we cannot filter by tracked sessions.
        session_agg: dict[tuple[str | None, str | None], dict[str, Any]] = {}
        for ue in usage_events:
            sid = ue.get("session_id")
            key = (ue.get("agent_name"), sid)
            if key not in session_agg:
                session_agg[key] = {
                    "agent_name": ue.get("agent_name"),
                    "session_id": ue.get("session_id"),
                    "vcpu_hours": 0.0,
                    "memory_gb_hours": 0.0,
                    "event_count": 0,
                    "first_timestamp": ue.get("event_timestamp"),
                    "last_timestamp": ue.get("event_timestamp"),
                    "first_epoch": ue.get("event_timestamp_epoch"),
                    "last_epoch": ue.get("event_timestamp_epoch"),
                }
            agg = session_agg[key]
            agg["vcpu_hours"] += ue["vcpu_hours"]
            agg["memory_gb_hours"] += ue["memory_gb_hours"]
            agg["event_count"] += 1
            evt_epoch = ue.get("event_timestamp_epoch")
            if evt_epoch is not None:
                if agg["first_epoch"] is None or evt_epoch < agg["first_epoch"]:
                    agg["first_epoch"] = evt_epoch
                    agg["first_timestamp"] = ue.get("event_timestamp")
                if agg["last_epoch"] is None or evt_epoch > agg["last_epoch"]:
                    agg["last_epoch"] = evt_epoch
                    agg["last_timestamp"] = ue.get("event_timestamp")

        # Build session-level results with computed costs
        sessions_out: list[dict[str, Any]] = []
        for agg in session_agg.values():
            cpu_cost_raw = round(agg["vcpu_hours"] * AGENTCORE_RUNTIME_PRICING["cpu_per_vcpu_hour"], 6)
            mem_cost = round(agg["memory_gb_hours"] * AGENTCORE_RUNTIME_PRICING["memory_per_gb_hour"], 6)
            cpu_cost = round(cpu_cost_raw * cpu_factor, 6)
            sessions_out.append({
                "agent_name": agg["agent_name"],
                "session_id": agg["session_id"],
                "event_count": agg["event_count"],
                "first_timestamp": agg["first_timestamp"],
                "last_timestamp": agg["last_timestamp"],
                "vcpu_hours": round(agg["vcpu_hours"], 8),
                "memory_gb_hours": round(agg["memory_gb_hours"], 8),
                "cpu_cost": cpu_cost,
                "memory_cost": mem_cost,
                "total_cost": round(cpu_cost + mem_cost, 6),
            })

        # Sort by first timestamp descending
        sessions_out.sort(key=lambda s: s.get("first_timestamp") or "", reverse=True)

        # Use first agent name from DB for display
        db_agent_name = agent_list[0].name
        db_agent_id = agent_list[0].id

        agent_results.append({
            "agent_id": db_agent_id,
            "agent_name": db_agent_name,
            "runtime_id": runtime_id,
            "log_group": log_group,
            "sessions": sessions_out,
            "total_cpu_cost": round(sum(s["cpu_cost"] for s in sessions_out), 6),
            "total_memory_cost": round(sum(s["memory_cost"] for s in sessions_out), 6),
            "total_cost": round(sum(s["total_cost"] for s in sessions_out), 6),
        })

    # ------------------------------------------------------------------
    # Memory actuals from APPLICATION_LOGS per memory resource (vendedlogs)
    # ------------------------------------------------------------------
    memory_results: list[dict[str, Any]] = []

    # Find all memory resources linked to agents in scope
    from app.models.config_entry import ConfigEntry
    agent_ids_in_scope = [a.id for a in agents]
    config_entries = db.query(ConfigEntry).filter(
        ConfigEntry.agent_id.in_(agent_ids_in_scope),
        ConfigEntry.key == "AGENT_CONFIG_JSON",
    ).all()

    # Map memory_id → set of agent IDs that use it
    memory_to_agent_ids: dict[str, set[int]] = {}
    for entry in config_entries:
        try:
            cfg = json.loads(entry.value)
            for res in cfg.get("integrations", {}).get("memory", {}).get("resources", []):
                mid = res.get("memory_id")
                if mid:
                    memory_to_agent_ids.setdefault(mid, set()).add(entry.agent_id)
        except (json.JSONDecodeError, TypeError):
            pass

    # Also include all Memory records in the DB (covers imported memories), filtered by group
    all_memories = db.query(Memory).filter(Memory.memory_id.isnot(None)).all()

    # Narrow to what the caller may see FIRST, then apply the requested group
    # as a further filter. The order is the whole point: this block used to
    # read `if group: ... elif not t-admin: ...`, so passing ?group= skipped
    # the caller's own restriction entirely and returned another group's
    # memory spend. The agents half of this route was fixed by
    # _agents_in_cost_scope; this half kept the original shape.
    all_memories = filter_visible_resources(all_memories, user, resource_label="memory resource")
    if group:
        all_memories = [m for m in all_memories if m.get_tags().get("loom:group") == group]

    for mem in all_memories:
        if mem.memory_id:
            memory_to_agent_ids.setdefault(mem.memory_id, set())

    for mid, agent_ids in memory_to_agent_ids.items():
        mem_record = db.query(Memory).filter(Memory.memory_id == mid).first()
        region = mem_record.region if mem_record else "us-east-1"
        display_name = mem_record.name if mem_record else mid

        log_group_name = f"/aws/vendedlogs/bedrock-agentcore/memory/APPLICATION_LOGS/{mid}"
        logger.info("[cost_actuals] Querying memory logs: %s (no session filter — memory session IDs differ from runtime)",
                     log_group_name)

        try:
            raw = get_memory_log_events(
                memory_id=mid, region=region,
                start_time_ms=start_ms, end_time_ms=end_ms,
            )
        except Exception as e:
            logger.warning("Failed to get memory logs for %s: %s", mid, e)
            continue

        if not raw:
            continue

        parsed = parse_memory_log_events(raw)
        logger.info("[cost_actuals] Memory %s: %d matched log events, %d retrievals, %d records stored, %d extractions, %d consolidations",
                     mid, parsed["total_log_events"], parsed["retrieve_records"], parsed["records_stored"],
                     parsed["extractions"], parsed["consolidations"])

        memory_results.append({
            "memory_id": mid,
            "memory_name": display_name,
            "log_group": log_group_name,
            **parsed,
        })

    return {
        "group": group,
        "days": days,
        "io_wait_discount_percent": round(io_discount * 100),
        "agents": agent_results,
        "memory": memory_results,
        "summary": {"total_events": total_events},
    }
