"""Usage-limit evaluation: matching, aggregation, and precedence decisions.

Called from the invoke endpoints as a pre-flight check, before a new
Invocation row is created. Enforcement is necessarily based on *already
completed* usage in the current window, since a request's own token/cost
usage isn't known until after it finishes — there's no way to meter or
cut off a request mid-stream.

Usage is summed live from the invocations table on every check: Loom writes
each invocation's measured tokens and cost when it finishes, so there is no
cache to keep fresh and no background job.

Only measured usage counts. An invocation whose tokens Loom had to estimate
(the agent didn't report usage) is left out of every sum, and agents that
don't report usage aren't checked at all (see ``Agent.usage_tracked``): an
estimate misses the system prompt, tools and tool loop, so a limit built on
it would mislead.
"""
import json
import logging
import math
from dataclasses import dataclass, field
from datetime import datetime, timedelta

from sqlalchemy import func
from sqlalchemy.orm import Session

from app.models.agent import Agent
from app.models.invocation import Invocation
from app.models.session import InvocationSession
from app.models.usage_limit import UsageLimit
from app.services.model_catalog import get_model_family, _normalize_model_id
from app.services.token_usage import USAGE_SOURCE_ESTIMATED

logger = logging.getLogger(__name__)

_ENFORCEMENT_RANK = {"warn": 0, "block": 1}

# Upper bound for a threshold: far above any real token or dollar cap, low
# enough to reject a typo or an overflow.
MAX_THRESHOLD = 1_000_000_000_000


@dataclass
class UsageDecision:
    enforcement: str | None = None  # None means no limit exceeded, proceed normally
    limit_name: str | None = None
    current_usage: float | None = None
    threshold: float | None = None
    measure: str | None = None
    warnings: list[str] = field(default_factory=list)

    def block_message(self) -> str:
        return (f"Usage limit '{self.limit_name}' exceeded "
                f"({self.current_usage}/{self.threshold} {self.measure})")


def threshold_error(threshold: float) -> str | None:
    """Why ``threshold`` isn't a usable limit, or None if it is."""
    if not math.isfinite(threshold) or threshold <= 0:
        return "threshold must be a number greater than 0"
    if threshold > MAX_THRESHOLD:
        return f"threshold must be at most {MAX_THRESHOLD:,}"
    return None


def _window_start(window: str, now: datetime) -> datetime:
    """Start of the current window for `now` (UTC).

    daily/weekly/monthly reset at a calendar boundary — usage snaps to
    zero right at that boundary, regardless of what was spent a minute
    before it. "rolling" is a trailing 24h window instead, for admins who
    want a sliding cap with no reset-boundary gaming.
    """
    if window == "daily":
        return now.replace(hour=0, minute=0, second=0, microsecond=0)
    if window == "weekly":
        start_of_day = now.replace(hour=0, minute=0, second=0, microsecond=0)
        return start_of_day - timedelta(days=start_of_day.weekday())
    if window == "monthly":
        return now.replace(day=1, hour=0, minute=0, second=0, microsecond=0)
    if window == "rolling":
        return now - timedelta(hours=24)
    logger.warning("Unknown usage limit window %r, defaulting to daily", window)
    return now.replace(hour=0, minute=0, second=0, microsecond=0)


def _limit_matches_scope(limit: UsageLimit, username: str, groups: list[str]) -> bool:
    scope = limit.get_scope()
    if scope.get("type") == "user":
        return scope.get("username") == username
    if scope.get("type") == "group":
        return scope.get("group") in groups
    return False


def _limit_matches_target(target: dict, model_id: str | None) -> bool:
    target_type = target.get("type", "all")
    if target_type == "all":
        return True
    # Only a model/family-specific target needs to know which model was
    # actually used -- an unresolvable model_id can't disqualify an "all"
    # target, but it must disqualify these more specific ones.
    if not model_id:
        return False
    if target_type == "model":
        return _normalize_model_id(target.get("model_id", "")) == _normalize_model_id(model_id)
    if target_type == "family":
        return target.get("family") == get_model_family(model_id)
    return False


def _matching_limits(db: Session, username: str, groups: list[str], model_id: str | None) -> list[UsageLimit]:
    """Enabled limits whose scope and target both apply to this request.

    Filtered in Python after one query for all enabled limits, since
    scope/target are JSON text — this table is expected to hold at most a
    few dozen admin-defined rows, not a hot-path performance concern.
    """
    candidates = db.query(UsageLimit).filter(UsageLimit.enabled == True).all()  # noqa: E712
    return [
        limit for limit in candidates
        if _limit_matches_scope(limit, username, groups)
        and _limit_matches_target(limit.get_target(), model_id)
    ]


def group_like_pattern(group: str) -> str:
    """A LIKE pattern matching ``group`` as one element of a session's groups.

    Sessions store their groups with ``json.dumps``, so the group is matched
    in that same encoding, quotes included: non-ASCII names come out as
    ``\\uXXXX`` and a quote inside a name is escaped, so the pattern can't
    match part of another group's name. Then LIKE's own wildcards and
    escape character are escaped so they match literally.
    """
    encoded = json.dumps(group)
    escaped = encoded.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
    return f"%{escaped}%"


def current_usage(db: Session, limit: UsageLimit, now: datetime | None = None) -> float:
    """Sum of `limit.measure` across measured invocations matching this
    limit's scope and target, in the current window.

    Computed directly in SQL with func.sum() rather than loading all matching
    rows into Python memory.

    "tokens" counts every token the model processed: uncached input, output,
    and cache reads and writes (``input_tokens`` excludes cached input).
    "budget" sums estimated_cost + compute_cost + memory_estimated_cost —
    the three cost components actually charged. idle_* costs are
    deliberately excluded: per their own column comments on Invocation,
    they're an unmeasurable upper bound, not a real charge.
    """
    window_start = _window_start(limit.window, now or datetime.utcnow())
    scope = limit.get_scope()
    query = (
        db.query(Invocation)
        .join(InvocationSession, Invocation.session_id == InvocationSession.session_id)
        .filter(Invocation.created_at >= window_start)
        .filter(Invocation.usage_source.isnot(None))
        .filter(Invocation.usage_source != USAGE_SOURCE_ESTIMATED)
    )
    if scope.get("type") == "user":
        query = query.filter(InvocationSession.user_id == scope.get("username"))
    elif scope.get("type") == "group":
        query = query.filter(InvocationSession.groups.like(group_like_pattern(scope.get("group", "")), escape="\\"))
    else:
        return 0.0

    target = limit.get_target()
    target_type = target.get("type", "all")
    if target_type == "model":
        target_model = target.get("model_id", "")
        norm_target = _normalize_model_id(target_model)
        query = query.filter((Invocation.model_id == target_model) | (Invocation.model_id == norm_target))
    elif target_type == "family":
        query = query.filter(Invocation.model_family == target.get("family"))

    if limit.measure == "tokens":
        metric = (
            func.coalesce(Invocation.input_tokens, 0)
            + func.coalesce(Invocation.output_tokens, 0)
            + func.coalesce(Invocation.cache_read_input_tokens, 0)
            + func.coalesce(Invocation.cache_write_input_tokens, 0)
        )
    else:
        metric = (
            func.coalesce(Invocation.estimated_cost, 0.0)
            + func.coalesce(Invocation.compute_cost, 0.0)
            + func.coalesce(Invocation.memory_estimated_cost, 0.0)
        )

    total = query.with_entities(func.sum(metric)).scalar()
    return float(total or 0.0)


def check_usage_limits(db: Session, username: str, groups: list[str], model_id: str | None) -> UsageDecision:
    """Evaluate all matching usage limits and return the single decision
    to act on.

    Precedence: among limits already exceeded, block wins over warn
    (most-restrictive-wins) — an exceeded "warn" limit never softens an
    exceeded "block" limit on a different scope. Limits not yet exceeded are
    ignored entirely, even if enabled and matching.
    """
    now = datetime.utcnow()
    decision = UsageDecision()

    for limit in _matching_limits(db, username, groups, model_id):
        usage = current_usage(db, limit, now)
        if usage < limit.threshold:
            continue

        if limit.enforcement == "warn":
            decision.warnings.append(
                f"Usage limit '{limit.name}' exceeded ({usage}/{limit.threshold} {limit.measure})"
            )

        current_rank = _ENFORCEMENT_RANK.get(decision.enforcement, -1)
        new_rank = _ENFORCEMENT_RANK.get(limit.enforcement, -1)
        if new_rank > current_rank:
            decision.enforcement = limit.enforcement
            decision.limit_name = limit.name
            decision.current_usage = usage
            decision.threshold = limit.threshold
            decision.measure = limit.measure

    return decision


def check_agent_usage_limits(db: Session, agent: Agent, username: str, groups: list[str],
                             runtime_model_id: str | None) -> UsageDecision:
    """The pre-flight check for invoking ``agent``: no decision at all when
    the agent doesn't report its usage, since limits don't apply to it."""
    if not agent.usage_tracked:
        return UsageDecision()
    model_id = runtime_model_id or agent.get_default_model_id()
    return check_usage_limits(db, username, groups, model_id)
