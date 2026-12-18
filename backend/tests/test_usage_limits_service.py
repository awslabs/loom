"""Tests for usage limit evaluation (matching, aggregation, precedence)."""
import json
import unittest
from datetime import datetime, timedelta, timezone

from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from app.db import Base
from app.models.agent import Agent
from app.models.session import InvocationSession
from app.models.invocation import Invocation
from app.models.usage_limit import UsageLimit
from app.services.usage_limits import (
    MAX_THRESHOLD, _window_start, check_agent_usage_limits, check_usage_limits, current_usage, threshold_error,
)
from app.services.model_catalog import get_model_family


class TestCheckUsageLimits(unittest.TestCase):
    def setUp(self):
        self.engine = create_engine(
            "sqlite:///:memory:",
            connect_args={"check_same_thread": False},
            poolclass=StaticPool,
        )
        Base.metadata.create_all(bind=self.engine)
        TestingSessionLocal = sessionmaker(autocommit=False, autoflush=False, bind=self.engine)
        self.db = TestingSessionLocal()

        self.agent = Agent(
            arn="arn:aws:bedrock-agentcore:us-east-1:123456789012:runtime/test-agent",
            runtime_id="test-agent",
            name="Test Agent",
            status="READY",
            region="us-east-1",
            account_id="123456789012",
            log_group="/aws/bedrock-agentcore/runtimes/test-agent-DEFAULT",
        )
        self.db.add(self.agent)
        self.db.commit()

    def tearDown(self):
        self.db.close()
        Base.metadata.drop_all(bind=self.engine)

    def _make_session(self, session_id, user_id, groups=None):
        session = InvocationSession(
            agent_id=self.agent.id,
            session_id=session_id,
            qualifier="DEFAULT",
            status="pending",
            created_at=datetime.now(timezone.utc),
            user_id=user_id,
            groups=json.dumps(groups or []),
        )
        self.db.add(session)
        self.db.commit()
        return session

    def _make_invocation(self, session_id, invocation_id, model_id,
                          input_tokens=0, output_tokens=0, estimated_cost=0.0,
                          cache_read=0, cache_write=0, usage_source="agent_reported", created_at=None):
        inv = Invocation(
            session_id=session_id,
            invocation_id=invocation_id,
            status="complete",
            prompt_text="test",
            model_id=model_id,
            model_family=get_model_family(model_id) if model_id else None,
            input_tokens=input_tokens,
            output_tokens=output_tokens,
            estimated_cost=estimated_cost,
            cache_read_input_tokens=cache_read,
            cache_write_input_tokens=cache_write,
            usage_source=usage_source,
            created_at=created_at or datetime.now(timezone.utc),
        )
        self.db.add(inv)
        self.db.commit()
        return inv

    def test_no_matching_limit_returns_no_enforcement(self):
        decision = check_usage_limits(self.db, "alice", [], "anthropic.claude-sonnet-4-6")
        self.assertIsNone(decision.enforcement)

    def test_exceeded_block_limit_triggers_block(self):
        limit = UsageLimit(
            name="Alice Cap",
            scope=json.dumps({"type": "user", "username": "alice"}),
            target=json.dumps({"type": "all"}),
            measure="tokens",
            threshold=100,
            window="daily",
            enforcement="block",
        )
        self.db.add(limit)
        self.db.commit()
        self._make_session("s1", "alice")
        self._make_invocation("s1", "i1", "anthropic.claude-sonnet-4-6", input_tokens=60, output_tokens=60)

        decision = check_usage_limits(self.db, "alice", [], "anthropic.claude-sonnet-4-6")
        self.assertEqual(decision.enforcement, "block")
        self.assertEqual(decision.current_usage, 120)

    def test_usage_under_threshold_does_not_trigger(self):
        limit = UsageLimit(
            name="Alice Cap",
            scope=json.dumps({"type": "user", "username": "alice"}),
            target=json.dumps({"type": "all"}),
            measure="tokens",
            threshold=1000,
            window="daily",
            enforcement="block",
        )
        self.db.add(limit)
        self.db.commit()
        self._make_session("s1", "alice")
        self._make_invocation("s1", "i1", "anthropic.claude-sonnet-4-6", input_tokens=10, output_tokens=10)

        decision = check_usage_limits(self.db, "alice", [], "anthropic.claude-sonnet-4-6")
        self.assertIsNone(decision.enforcement)

    def test_different_user_not_affected_by_others_usage(self):
        limit = UsageLimit(
            name="Alice Cap",
            scope=json.dumps({"type": "user", "username": "alice"}),
            target=json.dumps({"type": "all"}),
            measure="tokens",
            threshold=10,
            window="daily",
            enforcement="block",
        )
        self.db.add(limit)
        self.db.commit()
        self._make_session("s1", "alice")
        self._make_invocation("s1", "i1", "anthropic.claude-sonnet-4-6", input_tokens=100, output_tokens=100)

        decision = check_usage_limits(self.db, "bob", [], "anthropic.claude-sonnet-4-6")
        self.assertIsNone(decision.enforcement)

    def test_group_scope_matches_via_snapshotted_groups(self):
        limit = UsageLimit(
            name="Marketing Cap",
            scope=json.dumps({"type": "group", "group": "marketing"}),
            target=json.dumps({"type": "all"}),
            measure="tokens",
            threshold=50,
            window="daily",
            enforcement="warn",
        )
        self.db.add(limit)
        self.db.commit()
        self._make_session("s1", "carol", groups=["marketing"])
        self._make_invocation("s1", "i1", "anthropic.claude-sonnet-4-6", input_tokens=40, output_tokens=40)

        decision = check_usage_limits(self.db, "carol", ["marketing"], "anthropic.claude-sonnet-4-6")
        self.assertEqual(decision.enforcement, "warn")
        self.assertEqual(len(decision.warnings), 1)

    def test_model_family_target_matches_across_bedrock_and_litellm_ids(self):
        limit = UsageLimit(
            name="Anthropic Family Cap",
            scope=json.dumps({"type": "user", "username": "dave"}),
            target=json.dumps({"type": "family", "family": "anthropic"}),
            measure="tokens",
            threshold=10,
            window="daily",
            enforcement="block",
        )
        self.db.add(limit)
        self.db.commit()
        self._make_session("s1", "dave")
        self._make_invocation("s1", "i1", "anthropic.claude-sonnet-4-6", input_tokens=20, output_tokens=20)

        decision = check_usage_limits(self.db, "dave", [], "claude-3-opus")
        self.assertEqual(decision.enforcement, "block")

    def test_block_wins_over_warn_when_both_exceeded(self):
        warn_limit = UsageLimit(
            name="Erin Warn",
            scope=json.dumps({"type": "user", "username": "erin"}),
            target=json.dumps({"type": "all"}),
            measure="tokens",
            threshold=10,
            window="daily",
            enforcement="warn",
        )
        block_limit = UsageLimit(
            name="Erin Block",
            scope=json.dumps({"type": "user", "username": "erin"}),
            target=json.dumps({"type": "all"}),
            measure="tokens",
            threshold=10,
            window="daily",
            enforcement="block",
        )
        self.db.add(warn_limit)
        self.db.add(block_limit)
        self.db.commit()
        self._make_session("s1", "erin")
        self._make_invocation("s1", "i1", "anthropic.claude-sonnet-4-6", input_tokens=50, output_tokens=50)

        decision = check_usage_limits(self.db, "erin", [], "anthropic.claude-sonnet-4-6")
        self.assertEqual(decision.enforcement, "block")
        self.assertEqual(len(decision.warnings), 1)

    def test_budget_measure_sums_cost_components(self):
        limit = UsageLimit(
            name="Frank Budget",
            scope=json.dumps({"type": "user", "username": "frank"}),
            target=json.dumps({"type": "all"}),
            measure="budget",
            threshold=1.0,
            window="daily",
            enforcement="block",
        )
        self.db.add(limit)
        self.db.commit()
        self._make_session("s1", "frank")
        self._make_invocation("s1", "i1", "anthropic.claude-sonnet-4-6", estimated_cost=0.6)
        self._make_invocation("s1", "i2", "anthropic.claude-sonnet-4-6", estimated_cost=0.6)

        decision = check_usage_limits(self.db, "frank", [], "anthropic.claude-sonnet-4-6")
        self.assertEqual(decision.enforcement, "block")
        self.assertEqual(decision.current_usage, 1.2)

    def test_group_scope_escapes_like_wildcards(self):
        # Cognito group names can contain underscores, e.g. g-users-a_b.
        # Ensure that SQL LIKE does not treat '_' as a wildcard matching g-users-aXb.
        limit = UsageLimit(
            name="Underscore Group Cap",
            scope=json.dumps({"type": "group", "group": "g-users-a_b"}),
            target=json.dumps({"type": "all"}),
            measure="tokens",
            threshold=50,
            window="daily",
            enforcement="block",
        )
        self.db.add(limit)
        self.db.commit()

        # Session with group containing 'X' instead of '_'
        self._make_session("s_other", "other_user", groups=["g-users-aXb"])
        self._make_invocation("s_other", "i_other", "anthropic.claude-sonnet-4-6", input_tokens=100, output_tokens=100)

        # Check limit for a user in g-users-a_b: their usage should be 0 because g-users-aXb must not match!
        decision = check_usage_limits(self.db, "target_user", ["g-users-a_b"], "anthropic.claude-sonnet-4-6")
        self.assertIsNone(decision.enforcement)

    def test_session_to_dict_does_not_contain_groups(self):
        # Privacy: session owner's group memberships must not leak in session responses.
        session = self._make_session("s_priv", "alice", groups=["g-admins-security", "g-users"])
        data = session.to_dict()
        self.assertNotIn("groups", data)

    def _limit(self, name, scope, threshold, measure="tokens", window="daily", enforcement="block"):
        limit = UsageLimit(
            name=name, scope=json.dumps(scope), target=json.dumps({"type": "all"}),
            measure=measure, threshold=threshold, window=window, enforcement=enforcement,
        )
        self.db.add(limit)
        self.db.commit()
        return limit

    def test_tokens_measure_counts_cached_tokens(self):
        # input_tokens excludes cached input (#94), so cache reads and writes
        # are added on top: 10 + 10 + 500 + 100 = 620.
        self._limit("Cache Cap", {"type": "user", "username": "alice"}, 600)
        self._make_session("s_cache", "alice")
        self._make_invocation("s_cache", "i_cache", "anthropic.claude-sonnet-4-6",
                              input_tokens=10, output_tokens=10, cache_read=500, cache_write=100)
        decision = check_usage_limits(self.db, "alice", [], "anthropic.claude-sonnet-4-6")
        self.assertEqual(decision.enforcement, "block")
        self.assertEqual(decision.current_usage, 620.0)

    def test_estimated_usage_is_not_counted(self):
        self._limit("Measured Only", {"type": "user", "username": "alice"}, 100)
        self._make_session("s_est", "alice")
        self._make_invocation("s_est", "i_est", "anthropic.claude-sonnet-4-6",
                              input_tokens=500, usage_source="estimated")
        self._make_invocation("s_est", "i_none", "anthropic.claude-sonnet-4-6",
                              input_tokens=500, usage_source=None)
        self._make_invocation("s_est", "i_partial", "anthropic.claude-sonnet-4-6",
                              input_tokens=40, usage_source="partially_estimated")
        limit = self.db.query(UsageLimit).one()
        self.assertEqual(current_usage(self.db, limit), 40.0)

    def test_group_scope_matches_non_ascii_group_names(self):
        self._limit("Unicode Group", {"type": "group", "group": "équipe"}, 50)
        self._make_session("s_uni", "bob", groups=["équipe"])
        self._make_invocation("s_uni", "i_uni", "anthropic.claude-sonnet-4-6", input_tokens=60)
        decision = check_usage_limits(self.db, "carol", ["équipe"], None)
        self.assertEqual(decision.enforcement, "block")

    def test_group_scope_does_not_match_a_longer_group_name(self):
        # The group is matched as a whole list element, quotes included.
        self._limit("Exact Group", {"type": "group", "group": "eng"}, 50)
        self._make_session("s_long", "bob", groups=["eng-contractors", 'say "eng"'])
        self._make_invocation("s_long", "i_long", "anthropic.claude-sonnet-4-6", input_tokens=60)
        decision = check_usage_limits(self.db, "carol", ["eng"], None)
        self.assertIsNone(decision.enforcement)

    def test_every_limit_is_computed_live(self):
        # Warn and block both read the invocations table on each check.
        self._limit("Live Warn", {"type": "user", "username": "alice"}, 100, enforcement="warn")
        self._make_session("s_live", "alice")
        self.assertEqual(check_usage_limits(self.db, "alice", [], None).warnings, [])
        self._make_invocation("s_live", "i_live", "anthropic.claude-sonnet-4-6", input_tokens=150)
        decision = check_usage_limits(self.db, "alice", [], None)
        self.assertEqual(decision.enforcement, "warn")
        self.assertEqual(len(decision.warnings), 1)

    def test_block_message(self):
        self._limit("Msg Cap", {"type": "user", "username": "alice"}, 100)
        self._make_session("s_msg", "alice")
        self._make_invocation("s_msg", "i_msg", "anthropic.claude-sonnet-4-6", input_tokens=150)
        decision = check_usage_limits(self.db, "alice", [], None)
        self.assertEqual(decision.block_message(), "Usage limit 'Msg Cap' exceeded (150.0/100.0 tokens)")

    def test_window_excludes_invocations_before_it_started(self):
        limit = self._limit("Daily Cap", {"type": "user", "username": "alice"}, 1000)
        self._make_session("s_win", "alice")
        now = datetime.utcnow().replace(hour=12)
        start = _window_start("daily", now)
        self._make_invocation("s_win", "before", None, input_tokens=999, created_at=start - timedelta(seconds=1))
        self._make_invocation("s_win", "after", None, input_tokens=50, created_at=start + timedelta(seconds=1))
        self.assertEqual(current_usage(self.db, limit, now), 50.0)

    def test_rolling_window_is_the_last_24_hours(self):
        limit = self._limit("Rolling Cap", {"type": "user", "username": "alice"}, 1000, window="rolling")
        self._make_session("s_roll", "alice")
        now = datetime.utcnow()
        self._make_invocation("s_roll", "old", None, input_tokens=999, created_at=now - timedelta(hours=25))
        self._make_invocation("s_roll", "new", None, input_tokens=50, created_at=now - timedelta(hours=1))
        self.assertEqual(current_usage(self.db, limit, now), 50.0)


class TestThresholdError(unittest.TestCase):
    def test_accepts_positive_values(self):
        self.assertIsNone(threshold_error(0.01))
        self.assertIsNone(threshold_error(MAX_THRESHOLD))

    def test_rejects_zero_negative_and_non_finite(self):
        for value in (0, -5, float("nan"), float("inf"), float("-inf")):
            self.assertIsNotNone(threshold_error(value), value)

    def test_rejects_values_above_the_bound(self):
        self.assertIsNotNone(threshold_error(MAX_THRESHOLD * 10))


class TestUsageTracked(unittest.TestCase):
    def _agent(self, source, framework=None):
        return Agent(id=1, arn="arn", runtime_id="r", region="us-east-1", account_id="123456789012",
                     source=source, agent_framework=framework)

    def test_managed_and_loom_deployed_agents_are_tracked(self):
        self.assertTrue(self._agent("harness").usage_tracked)
        self.assertTrue(self._agent("deploy", "strands").usage_tracked)
        self.assertTrue(self._agent("deploy", "adk").usage_tracked)

    def test_registered_agents_are_not_tracked(self):
        self.assertFalse(self._agent("register").usage_tracked)
        self.assertFalse(self._agent(None).usage_tracked)
        self.assertFalse(self._agent("deploy", None).usage_tracked)

    def test_usage_tracked_reaches_the_agent_response(self):
        from app.routers.agents import AgentResponse
        agent = self._agent("register")
        data = {**agent.to_dict(), "registered_at": None, "last_refreshed_at": None}
        self.assertIs(AgentResponse(**data, active_session_count=0).usage_tracked, False)
        data = {**self._agent("harness").to_dict(), "registered_at": None, "last_refreshed_at": None}
        self.assertIs(AgentResponse(**data, active_session_count=0).usage_tracked, True)

    def test_untracked_agent_skips_the_check(self):
        # No database access at all: limits don't apply to the agent.
        decision = check_agent_usage_limits(None, self._agent("register"), "alice", [], None)  # type: ignore[arg-type]
        self.assertIsNone(decision.enforcement)
        self.assertEqual(decision.warnings, [])


if __name__ == "__main__":
    unittest.main()
