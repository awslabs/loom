"""Stored credentials must not follow an authorizer's discovery URL to a new host.

Linked users' refresh tokens, the user client secret and (for non-Cognito
authorizers) the M2M credential secrets are all sent to the token endpoint the
discovery document names. The trusted-host check can't protect them on a
repoint: get_trusted_oauth_hosts() includes every authorizer's discovery host,
so the new one is trusted as soon as it is saved. A security:write admin could
change the URL and collect them. The rule is the same as an IdP's issuer
change: secrets entered for the old IdP are dropped and must be re-entered.
"""
import json
import unittest
from unittest.mock import MagicMock, patch

from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from app.db import Base, get_db
from app.main import app
from app.models.authorizer_config import AuthorizerConfig
from app.models.authorizer_credential import AuthorizerCredential
from app.services import authorizer_linking

OLD = "https://idp.example.com/.well-known/openid-configuration"
ROTATED = "rotated"
NEW = "https://attacker.example.net/.well-known/openid-configuration"
USER_CLIENT_ARN = "arn:aws:secretsmanager:us-east-1:123456789012:secret:loom/authorizers/1/user-client-secret"
M2M_ARN = "arn:aws:secretsmanager:us-east-1:123456789012:secret:loom/authorizers/1/credentials/m2m"


class TestDiscoveryChangeDropsCredentials(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.engine = create_engine(
            "sqlite:///:memory:", connect_args={"check_same_thread": False}, poolclass=StaticPool,
        )
        Base.metadata.create_all(bind=cls.engine)
        cls.Session = sessionmaker(autocommit=False, autoflush=False, bind=cls.engine)

    def setUp(self) -> None:
        self.db = self.Session()
        app.dependency_overrides[get_db] = lambda: self.db
        self.client = TestClient(app)
        self.purge = patch("app.services.authorizer_linking.purge_user_tokens", return_value=2).start()
        self.delete_secret = patch("app.routers.security.delete_secret").start()
        self.store_secret = patch("app.routers.security.store_secret", return_value="arn:new").start()
        self.put_secret = patch("app.routers.security.put_secret_value", return_value="arn:put").start()

    def tearDown(self) -> None:
        patch.stopall()
        self.db.rollback()
        self.db.close()
        app.dependency_overrides.clear()
        Base.metadata.drop_all(bind=self.engine)
        Base.metadata.create_all(bind=self.engine)

    def _authorizer(self, authorizer_type: str = "other", pool_id: str | None = None) -> int:
        auth = AuthorizerConfig(
            name="linked-auth", authorizer_type=authorizer_type, pool_id=pool_id, discovery_url=OLD,
            allowed_audience="[]", allowed_clients="[]", allowed_scopes="[]",
            user_client_id="user-client", user_client_secret_arn=USER_CLIENT_ARN,
        )
        auth.set_tags({"loom:group": "demo"})
        self.db.add(auth)
        self.db.flush()
        self.db.add(AuthorizerCredential(
            authorizer_config_id=auth.id, label="m2m", client_id="m2m-client", client_secret_arn=M2M_ARN,
        ))
        self.db.commit()
        return auth.id

    def _reload(self, auth_id: int) -> tuple[AuthorizerConfig, AuthorizerCredential]:
        self.db.expire_all()
        auth = self.db.query(AuthorizerConfig).filter(AuthorizerConfig.id == auth_id).one()
        cred = self.db.query(AuthorizerCredential).filter(AuthorizerCredential.authorizer_config_id == auth_id).one()
        return auth, cred

    def test_repoint_drops_linked_tokens_and_secrets(self) -> None:
        auth_id = self._authorizer()
        resp = self.client.put(f"/api/security/authorizers/{auth_id}", json={"discovery_url": NEW})
        self.assertEqual(resp.status_code, 200, resp.text)

        self.purge.assert_called_once()
        self.assertEqual(self.purge.call_args.args[0], auth_id)
        auth, cred = self._reload(auth_id)
        self.assertIsNone(auth.user_client_secret_arn)
        self.assertIsNone(cred.client_secret_arn)
        deleted = {c.args[0] for c in self.delete_secret.call_args_list}
        self.assertEqual(deleted, {USER_CLIENT_ARN, M2M_ARN})

    def test_new_user_client_secret_in_the_same_request_is_kept(self) -> None:
        auth_id = self._authorizer()
        resp = self.client.put(
            f"/api/security/authorizers/{auth_id}",
            json={"discovery_url": NEW, "user_client_secret": ROTATED},
        )
        self.assertEqual(resp.status_code, 200, resp.text)
        auth, _ = self._reload(auth_id)
        self.assertIsNotNone(auth.user_client_secret_arn)
        self.assertNotIn(USER_CLIENT_ARN, {c.args[0] for c in self.delete_secret.call_args_list})

    def test_unchanged_discovery_url_drops_nothing(self) -> None:
        auth_id = self._authorizer()
        resp = self.client.put(
            f"/api/security/authorizers/{auth_id}", json={"discovery_url": OLD, "allowed_scopes": ["openid"]},
        )
        self.assertEqual(resp.status_code, 200, resp.text)
        self.purge.assert_not_called()
        self.delete_secret.assert_not_called()
        auth, cred = self._reload(auth_id)
        self.assertEqual((auth.user_client_secret_arn, cred.client_secret_arn), (USER_CLIENT_ARN, M2M_ARN))

    def test_cognito_pool_credentials_survive_a_discovery_change(self) -> None:
        """Their token comes from the Cognito pool, not the discovery document."""
        auth_id = self._authorizer("cognito", "us-east-1_abc")
        self.client.put(f"/api/security/authorizers/{auth_id}", json={"discovery_url": NEW})
        _, cred = self._reload(auth_id)
        self.assertEqual(cred.client_secret_arn, M2M_ARN)

    def test_two_step_repoint_then_type_switch_still_drops_credentials(self) -> None:
        """Repoint while Cognito (credentials kept), then switch to "other" so
        the credentials would go to the repointed document: must be cleared."""
        auth_id = self._authorizer("cognito", "us-east-1_abc")
        self.client.put(f"/api/security/authorizers/{auth_id}", json={"discovery_url": NEW})
        resp = self.client.put(f"/api/security/authorizers/{auth_id}", json={"authorizer_type": "other"})
        self.assertEqual(resp.status_code, 200, resp.text)
        _, cred = self._reload(auth_id)
        self.assertIsNone(cred.client_secret_arn)

    def test_delete_purges_linked_tokens(self) -> None:
        auth_id = self._authorizer()
        resp = self.client.delete(f"/api/security/authorizers/{auth_id}")
        self.assertEqual(resp.status_code, 204, resp.text)
        self.purge.assert_called_once()


class TestLinkedTokenBinding(unittest.TestCase):
    def setUp(self) -> None:
        authorizer_linking._token_cache.clear()

    def test_token_linked_under_another_discovery_url_is_refused_before_any_request(self) -> None:
        payload = json.dumps({"refresh_token": "rt", "discovery_url": OLD})
        with patch("app.services.authorizer_linking.get_secret", return_value=payload), \
                patch("app.services.authorizer_linking.fetch_discovery") as fetch, \
                patch("app.services.authorizer_linking.safe_post") as post:
            self.assertIsNone(authorizer_linking.resolve_access_token(1, "sub", "us-east-1", NEW, "user-client"))
            fetch.assert_not_called()
            post.assert_not_called()

    def test_store_records_the_discovery_url(self) -> None:
        with patch("app.services.authorizer_linking.store_secret", return_value="arn") as store:
            authorizer_linking.store_user_tokens(1, "sub", "rt", "us-east-1", discovery_url=OLD)
        self.assertEqual(json.loads(store.call_args.kwargs["secret_value"])["discovery_url"], OLD)

    def test_purge_matches_this_authorizer_only(self) -> None:
        """Secrets Manager's name filter is a prefix match; authorizer 1 must
        not take authorizer 12's linked tokens with it."""
        client = MagicMock()
        client.get_paginator.return_value.paginate.return_value = [{"SecretList": [
            {"Name": "loom/authorizers/1/user-tokens/alice"},
            {"Name": "loom/authorizers/12/user-tokens/bob"},
        ]}]
        authorizer_linking._token_cache[(1, "alice")] = ("tok", 9e9)
        authorizer_linking._token_cache[(12, "bob")] = ("tok", 9e9)
        with patch("boto3.client", return_value=client), \
                patch("app.services.authorizer_linking.delete_secret") as delete:
            self.assertEqual(authorizer_linking.purge_user_tokens(1, "us-east-1"), 1)
        self.assertEqual([c.args[0] for c in delete.call_args_list], ["loom/authorizers/1/user-tokens/alice"])
        self.assertNotIn((1, "alice"), authorizer_linking._token_cache)
        self.assertIn((12, "bob"), authorizer_linking._token_cache)


if __name__ == "__main__":
    unittest.main()
