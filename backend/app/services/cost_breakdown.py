"""Cost attribution by agent, user, group or day (issue #21).

One query shape serves every breakdown: invocations joined to their session,
filtered by scope and by any combination of agents, users, IdP groups, agent
groups and a day window, then summed with SQL ``GROUP BY``. Nothing is cached
or computed in the background.

Two kinds of group are reported, labeled separately because they mean
different things:

- **IdP group** (``idp_group``): the caller's identity-provider groups,
  recorded on the session when it was created (``InvocationSession.groups``).
  Historical usage stays with the groups the user had at the time. A session
  belongs to every group its user was in, so IdP-group rows can add up to
  more than the total.
- **Agent group** (``agent_group``): the agent's ``loom:group`` tag, read now.
  Each invocation has exactly one, so these rows add up to the total.

Usage with no user, or no recorded IdP group, lands in an explicit
"Unattributed" row rather than being dropped.
"""
from __future__ import annotations

import json
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Any, Iterable

from sqlalchemy import false, func, or_
from sqlalchemy.orm import Query, Session

from app.dependencies.auth import UserInfo
from app.models.agent import Agent
from app.models.invocation import Invocation
from app.models.session import InvocationSession
from app.routers.utils import caller_group_tags
from app.services.usage_limits import group_like_pattern

DIMENSIONS = ("agent", "user", "idp_group", "agent_group", "day")
# Callers without costs:read see only their own usage, by agent or by day.
SELF_DIMENSIONS = ("agent", "day")

UNATTRIBUTED_KEY = ""
UNATTRIBUTED_LABEL = "Unattributed"
OTHER_GROUPS_KEY = "__other__"
OTHER_GROUPS_LABEL = "Other groups"
UNTAGGED_LABEL = "Untagged"

# Only IdP groups that grant access are reported. Type groups (t-admin,
# t-user) only choose which UI a user sees.
_TYPE_GROUP_PREFIX = "t-"

SUM_COLUMNS = {
    "input_tokens": Invocation.input_tokens,
    "output_tokens": Invocation.output_tokens,
    "cache_read_input_tokens": Invocation.cache_read_input_tokens,
    "cache_write_input_tokens": Invocation.cache_write_input_tokens,
    "estimated_cost": Invocation.estimated_cost,
    "duration_ms": Invocation.client_duration_ms,
    "idle_cpu_cost": Invocation.idle_cpu_cost,
    "idle_memory_cost": Invocation.idle_memory_cost,
    "stm_cost": Invocation.stm_cost,
    "ltm_cost": Invocation.ltm_cost,
}


def empty_sums() -> dict[str, float]:
    return {"invocations": 0, **{k: 0 for k in SUM_COLUMNS}}


def add_sums(into: dict[str, float], other: dict[str, float]) -> None:
    for key, value in other.items():
        into[key] = into.get(key, 0) + (value or 0)


def derive_costs(sums: dict[str, float], cpu_factor: float, pricing: dict[str, float]) -> dict[str, Any]:
    """Cost fields for summed invocation columns, the way the cost dashboard
    computes them: runtime CPU and memory are recomputed from duration at
    current pricing, CPU gets the I/O-wait discount, and idle cost is memory
    only. Every field is linear in the sums, so any grouping adds up."""
    hours = (sums.get("duration_ms") or 0) / 1000 / 3600
    compute_cpu = hours * pricing["default_vcpu"] * pricing["cpu_per_vcpu_hour"]
    compute_mem = hours * pricing["default_memory_gb"] * pricing["memory_per_gb_hour"]
    rt_cpu = compute_cpu * cpu_factor
    idle_mem = sums.get("idle_memory_cost") or 0.0
    stm = sums.get("stm_cost") or 0.0
    ltm = sums.get("ltm_cost") or 0.0
    model = sums.get("estimated_cost") or 0.0
    runtime = rt_cpu + compute_mem + idle_mem
    memory = stm + ltm
    total = model + runtime + memory
    count = int(sums.get("invocations") or 0)
    return {
        "total_invocations": count,
        "total_input_tokens": int(sums.get("input_tokens") or 0),
        "total_output_tokens": int(sums.get("output_tokens") or 0),
        "total_cache_read_input_tokens": int(sums.get("cache_read_input_tokens") or 0),
        "total_cache_write_input_tokens": int(sums.get("cache_write_input_tokens") or 0),
        "total_estimated_cost": round(model, 6),
        "total_compute_cpu_cost": round(rt_cpu, 6),
        "total_compute_memory_cost": round(compute_mem, 6),
        "total_idle_cpu_cost": round(sums.get("idle_cpu_cost") or 0.0, 6),
        "total_idle_memory_cost": round(idle_mem, 6),
        "total_stm_cost": round(stm, 6),
        "total_ltm_cost": round(ltm, 6),
        "model_cost": round(model, 6),
        "runtime_cost": round(runtime, 6),
        "memory_cost": round(memory, 6),
        "total_cost": round(total, 6),
        "avg_cost_per_invocation": round(total / count, 6) if count else 0.0,
    }


def reported_groups(groups_json: str | None) -> list[str]:
    """The access-granting IdP groups recorded on a session, in order."""
    if not groups_json:
        return []
    try:
        groups = json.loads(groups_json)
    except (json.JSONDecodeError, TypeError):
        return []
    if not isinstance(groups, list):
        return []
    return [g for g in groups if isinstance(g, str) and g and not g.startswith(_TYPE_GROUP_PREFIX)]


@dataclass
class BreakdownFilters:
    agent_ids: list[int] = field(default_factory=list)
    # "" (UNATTRIBUTED_KEY) selects usage with no user.
    users: list[str] = field(default_factory=list)
    idp_groups: list[str] = field(default_factory=list)
    agent_groups: list[str] = field(default_factory=list)
    days: int = 30


@dataclass
class BreakdownScope:
    """What the caller may see.

    ``agent_ids`` None means every agent (super-admin). ``self_user`` set
    means only that user's own usage. ``group_tags`` None means every IdP
    group is shown by name; otherwise only groups for those ``loom:group``
    tags are (``g-users-<tag>`` and ``g-admins-<tag>``), and the rest fold
    into "Other groups".
    """
    kind: str  # "all", "group" or "self"
    agent_ids: list[int] | None
    self_user: str | None = None
    group_tags: set[str] | None = None


def resolve_scope(db: Session, user: UserInfo, visible_agent_ids: list[int] | None) -> BreakdownScope:
    if "costs:read" not in user.scopes:
        return BreakdownScope(kind="self", agent_ids=None, self_user=user.username)
    if visible_agent_ids is None:
        return BreakdownScope(kind="all", agent_ids=[a.id for a in db.query(Agent.id).all()])
    return BreakdownScope(kind="group", agent_ids=list(visible_agent_ids),
                          group_tags=set(caller_group_tags(user) or []))


def _scoped_query(db: Session, scope: BreakdownScope, days: int) -> Query:
    query = db.query(Invocation).join(
        InvocationSession, Invocation.session_id == InvocationSession.session_id
    )
    if scope.self_user is not None:
        # A caller with no username has no usage of their own to show: an
        # empty name must not match other nameless callers' sessions.
        query = query.filter(InvocationSession.user_id == scope.self_user) if scope.self_user \
            else query.filter(false())
    if scope.agent_ids is not None:
        query = query.filter(InvocationSession.agent_id.in_(scope.agent_ids or [-1]))
    if days > 0:
        query = query.filter(Invocation.created_at >= datetime.utcnow() - timedelta(days=days))
    return query


def _apply_filters(query: Query, filters: BreakdownFilters, agents: dict[int, Agent]) -> Query:
    agent_ids = set(filters.agent_ids)
    if filters.agent_groups:
        wanted = set(filters.agent_groups)
        by_group = {aid for aid, a in agents.items()
                    if (a.get_tags().get("loom:group") or "") in wanted}
        agent_ids = agent_ids & by_group if agent_ids else by_group
        if not agent_ids:
            agent_ids = {-1}
    if agent_ids:
        query = query.filter(InvocationSession.agent_id.in_(agent_ids))
    if filters.users:
        named = [u for u in filters.users if u != UNATTRIBUTED_KEY]
        clauses = []
        if named:
            clauses.append(InvocationSession.user_id.in_(named))
        if UNATTRIBUTED_KEY in filters.users:
            clauses.append(InvocationSession.user_id.is_(None))
        query = query.filter(or_(*clauses))
    if filters.idp_groups:
        query = query.filter(or_(*(
            InvocationSession.groups.like(group_like_pattern(g), escape="\\") for g in filters.idp_groups
        )))
    return query


def _sums_by(query: Query, key_column: Any) -> list[tuple[Any, dict[str, float]]]:
    columns = [func.count(Invocation.id)] + [func.sum(c) for c in SUM_COLUMNS.values()]
    entities = [key_column, *columns] if key_column is not None else columns
    rows = query.with_entities(*entities)
    if key_column is not None:
        rows = rows.group_by(key_column)
    out: list[tuple[Any, dict[str, float]]] = []
    for row in rows.all():
        values = list(row)
        key = values.pop(0) if key_column is not None else None
        sums = {"invocations": values[0] or 0}
        sums.update({name: values[i + 1] or 0 for i, name in enumerate(SUM_COLUMNS)})
        out.append((key, sums))
    return out


def _group_tag(group: str) -> str | None:
    """The loom:group tag an IdP group belongs to, if it follows the naming rule."""
    for prefix in ("g-users-", "g-admins-"):
        if group.startswith(prefix):
            return group[len(prefix):]
    return None


def visible_idp_group(group: str, scope: BreakdownScope) -> bool:
    """Whether the caller may see ``group`` by name."""
    return scope.group_tags is None or _group_tag(group) in scope.group_tags


def _group_label(group: str, scope: BreakdownScope) -> tuple[str, str]:
    if not visible_idp_group(group, scope):
        return OTHER_GROUPS_KEY, OTHER_GROUPS_LABEL
    return group, group


def _fold(pairs: Iterable[tuple[Any, dict[str, float]]], keys_for: Any) -> dict[str, tuple[str, dict[str, float]]]:
    folded: dict[str, tuple[str, dict[str, float]]] = {}
    for raw, sums in pairs:
        for key, label in keys_for(raw):
            if key not in folded:
                folded[key] = (label, empty_sums())
            add_sums(folded[key][1], sums)
    return folded


def _facets(query: Query, scope: BreakdownScope, agents: dict[int, Agent]) -> dict[str, list[Any]]:
    agent_ids = sorted({aid for (aid,) in query.with_entities(InvocationSession.agent_id).distinct().all()})
    facets: dict[str, list[Any]] = {
        "agents": [{"id": aid, "name": _agent_label(aid, agents)} for aid in agent_ids],
    }
    if scope.kind == "self":
        return facets
    users = {u for (u,) in query.with_entities(InvocationSession.user_id).distinct().all()}
    groups: set[str] = set()
    for (raw,) in query.with_entities(InvocationSession.groups).distinct().all():
        groups.update(_group_label(g, scope)[0] for g in reported_groups(raw))
    groups.discard(OTHER_GROUPS_KEY)
    facets["users"] = sorted(u for u in users if u)
    facets["idp_groups"] = sorted(groups)
    facets["agent_groups"] = sorted({
        agents[aid].get_tags().get("loom:group") for aid in agent_ids
        if aid in agents and agents[aid].get_tags().get("loom:group")
    })
    return facets


def _agent_label(agent_id: int, agents: dict[int, Agent]) -> str:
    agent = agents.get(agent_id)
    return (agent.name or agent.runtime_id) if agent else f"Deleted agent #{agent_id}"


def cost_breakdown(
    db: Session,
    scope: BreakdownScope,
    dimension: str,
    filters: BreakdownFilters,
    cpu_factor: float,
    pricing: dict[str, float],
) -> dict[str, Any]:
    """Rows of cost by ``dimension`` for the filtered usage in ``scope``."""
    agents = {a.id: a for a in db.query(Agent).all()}
    scoped = _scoped_query(db, scope, filters.days)
    query = _apply_filters(scoped, filters, agents)

    if dimension == "agent":
        folded = _fold(_sums_by(query, InvocationSession.agent_id),
                       lambda aid: [(str(aid), _agent_label(aid, agents))])
    elif dimension == "user":
        folded = _fold(_sums_by(query, InvocationSession.user_id),
                       lambda u: [(u, u)] if u else [(UNATTRIBUTED_KEY, UNATTRIBUTED_LABEL)])
    elif dimension == "idp_group":
        def group_keys(raw: str | None) -> list[tuple[str, str]]:
            keys = dict(_group_label(g, scope) for g in reported_groups(raw))
            return list(keys.items()) or [(UNATTRIBUTED_KEY, UNATTRIBUTED_LABEL)]
        folded = _fold(_sums_by(query, InvocationSession.groups), group_keys)
    elif dimension == "agent_group":
        def agent_group_keys(aid: int) -> list[tuple[str, str]]:
            tag = agents[aid].get_tags().get("loom:group") if aid in agents else None
            return [(tag, tag)] if tag else [(UNATTRIBUTED_KEY, UNTAGGED_LABEL)]
        folded = _fold(_sums_by(query, InvocationSession.agent_id), agent_group_keys)
    elif dimension == "day":
        folded = _fold(_sums_by(query, func.date(Invocation.created_at)),
                       lambda d: [(str(d), str(d))])
    else:
        raise ValueError(f"Unknown dimension {dimension!r}")

    rows = [{"key": key, "label": label, **derive_costs(sums, cpu_factor, pricing)}
            for key, (label, sums) in folded.items()]
    if dimension == "day":
        rows.sort(key=lambda r: r["key"])
    else:
        rows.sort(key=lambda r: (-r["total_cost"], r["label"]))

    total_sums = _sums_by(query, None)
    totals = derive_costs(total_sums[0][1] if total_sums else empty_sums(), cpu_factor, pricing)
    return {
        "dimension": dimension,
        "days": filters.days,
        "scope": scope.kind,
        # IdP-group rows overlap: a session counts in each of its user's groups.
        "rows_overlap": dimension == "idp_group",
        "rows": rows,
        "totals": totals,
        "facets": _facets(scoped, scope, agents),
    }
