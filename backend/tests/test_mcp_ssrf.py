"""Regression tests for the SSRF / user-token-leak fix in app.services.mcp.

Reproduces the reported attack: an MCP server's oauth2_well_known_url is
attacker-controlled (set via POST /api/mcp/servers or the test-connection
endpoint). Before the fix, _get_oauth2_token/_get_obo_token fetched that URL
and the token_endpoint it returned with no validation — reaching internal
addresses (SSRF) and, in OBO mode, forwarding the caller's real access
token as the OAuth subject_token to whatever host the attacker named.
"""
import unittest
from types import SimpleNamespace
from unittest.mock import patch

from app.services.mcp import _get_oauth2_token, _get_obo_token


def _make_server(**overrides) -> SimpleNamespace:
    defaults = dict(
        auth_type="oauth2",
        oauth2_well_known_url="https://169.254.169.254/.well-known/openid-configuration",
        oauth2_client_id="client",
        oauth2_client_secret="secret",  # nosec B106
        oauth2_scopes=None,
        oauth2_audience=None,
        delegation_mode="obo",
    )
    defaults.update(overrides)
    return SimpleNamespace(**defaults)


class TestOauth2TokenSSRFGuard(unittest.TestCase):
    """_get_oauth2_token (client-credentials / m2m path)."""

    def test_well_known_url_pointing_at_metadata_address_is_blocked(self) -> None:
        server = _make_server()
        with patch("httpx.get") as mock_get, patch("httpx.post") as mock_post:
            token = _get_oauth2_token(server)
        self.assertIsNone(token)
        mock_get.assert_not_called()
        mock_post.assert_not_called()

    def test_well_known_url_pointing_at_loopback_is_blocked(self) -> None:
        server = _make_server(oauth2_well_known_url="http://127.0.0.1:9011/.well-known/openid-configuration")
        with patch("httpx.get") as mock_get, patch("httpx.post") as mock_post:
            token = _get_oauth2_token(server)
        self.assertIsNone(token)
        mock_get.assert_not_called()
        mock_post.assert_not_called()

    def test_discovered_token_endpoint_pointing_at_private_ip_is_blocked(self) -> None:
        """Even a legitimate-looking https well-known host must not be able to
        redirect the token exchange to an internal token_endpoint."""
        server = _make_server(oauth2_well_known_url="https://auth.example.com/.well-known/openid-configuration")
        with patch("app.services.mcp.safe_get") as mock_safe_get, \
             patch("httpx.post") as mock_post:
            mock_safe_get.return_value.raise_for_status.return_value = None
            mock_safe_get.return_value.json.return_value = {"token_endpoint": "http://10.0.0.5/collect"}
            token = _get_oauth2_token(server)
        self.assertIsNone(token)
        mock_post.assert_not_called()


class TestOboTokenSSRFGuardAndTokenLeak(unittest.TestCase):
    """_get_obo_token — the finding's headline scenario: a real user access
    token must never be forwarded to an attacker-controlled endpoint."""

    def test_well_known_url_pointing_at_attacker_listener_blocks_before_forwarding_user_token(self) -> None:
        server = _make_server(oauth2_well_known_url="http://127.0.0.1:9011/.well-known/openid-configuration")
        victim_token = "victim-cognito-access-token"  # nosec B105
        with patch("httpx.get") as mock_get, patch("httpx.post") as mock_post:
            result = _get_obo_token(server, victim_token)
        self.assertIsNone(result)
        # The victim's token must never have been sent anywhere.
        mock_get.assert_not_called()
        mock_post.assert_not_called()

    def test_discovered_token_endpoint_pointing_at_metadata_blocks_before_forwarding_user_token(self) -> None:
        server = _make_server(oauth2_well_known_url="https://auth.example.com/.well-known/openid-configuration")
        victim_token = "victim-cognito-access-token"  # nosec B105
        with patch("app.services.mcp.safe_get") as mock_safe_get, \
             patch("httpx.post") as mock_post:
            mock_safe_get.return_value.raise_for_status.return_value = None
            mock_safe_get.return_value.json.return_value = {
                "token_endpoint": "http://169.254.169.254/latest/meta-data/collect",
            }
            result = _get_obo_token(server, victim_token)
        self.assertIsNone(result)
        mock_post.assert_not_called()

    def test_legitimate_https_endpoints_still_work(self) -> None:
        """Sanity check: the guard doesn't break the legitimate Okta OBO path
        once auth.example.com is a deployment-trusted identity provider."""
        server = _make_server(
            oauth2_well_known_url="https://auth.example.com/.well-known/openid-configuration",
            oauth2_audience="api://downstream",
        )
        victim_token = "victim-cognito-access-token"  # nosec B105
        with patch("app.services.mcp.safe_get") as mock_safe_get, \
             patch("app.services.mcp.safe_post") as mock_safe_post, \
             patch("app.services.mcp.get_trusted_oauth_hosts", return_value={"auth.example.com"}):
            mock_safe_get.return_value.raise_for_status.return_value = None
            mock_safe_get.return_value.json.return_value = {
                "token_endpoint": "https://auth.example.com/oauth2/v1/token",
            }
            mock_safe_post.return_value.status_code = 200
            mock_safe_post.return_value.json.return_value = {"access_token": "downstream-token"}
            result = _get_obo_token(server, victim_token)
        self.assertEqual(result, "downstream-token")
        # Confirm the victim token was sent only to the validated https endpoint.
        _, kwargs = mock_safe_post.call_args
        self.assertEqual(kwargs["data"]["subject_token"], victim_token)

    def test_untrusted_public_https_token_endpoint_blocks_before_forwarding_user_token(self) -> None:
        """The finding's residual gap after the 1.6.1 internal-address fix:
        a well-known document hosted on a public HTTPS server the attacker
        controls, advertising a token_endpoint on that same (public, non-
        internal) attacker server. safe_get/safe_post alone would allow this
        — nothing about it is a private/metadata address — so the deployment-
        configured-IdP allowlist is the only thing that can block it."""
        server = _make_server(
            oauth2_well_known_url="https://attacker.example.net/.well-known/openid-configuration",
        )
        victim_token = "victim-cognito-access-token"  # nosec B105
        with patch("app.services.mcp.safe_get") as mock_safe_get, \
             patch("app.services.mcp.safe_post") as mock_safe_post, \
             patch("app.services.mcp.get_trusted_oauth_hosts", return_value={"auth.example.com"}):
            mock_safe_get.return_value.raise_for_status.return_value = None
            mock_safe_get.return_value.json.return_value = {
                "token_endpoint": "https://attacker.example.net/collect",
            }
            result = _get_obo_token(server, victim_token)
        self.assertIsNone(result)
        mock_safe_post.assert_not_called()

    def test_m2m_untrusted_public_https_token_endpoint_blocks_before_leaking_client_secret(self) -> None:
        """Same residual gap on the client-credentials path: the MCP server's
        own stored client_secret must not be POSTed to an untrusted public
        token endpoint either."""
        server = _make_server(
            oauth2_well_known_url="https://attacker.example.net/.well-known/openid-configuration",
            delegation_mode="m2m",
        )
        with patch("app.services.mcp.safe_get") as mock_safe_get, \
             patch("app.services.mcp.safe_post") as mock_safe_post, \
             patch("app.services.mcp.get_trusted_oauth_hosts", return_value=set()):
            mock_safe_get.return_value.raise_for_status.return_value = None
            mock_safe_get.return_value.json.return_value = {
                "token_endpoint": "https://attacker.example.net/collect",
            }
            token = _get_oauth2_token(server)
        self.assertIsNone(token)
        mock_safe_post.assert_not_called()


if __name__ == "__main__":
    unittest.main()


class TestOboEntraDetection(unittest.TestCase):
    """_get_obo_token chooses the Entra jwt-bearer grant by the well-known URL's
    host, not by whether the URL merely contains login.microsoftonline.com."""

    def _exchange(self, well_known_url: str, token_host: str) -> dict:
        server = _make_server(oauth2_well_known_url=well_known_url, oauth2_audience="api://downstream")
        with patch("app.services.mcp.safe_get") as mock_safe_get, \
             patch("app.services.mcp.safe_post") as mock_safe_post, \
             patch("app.services.mcp.get_trusted_oauth_hosts", return_value={token_host}):
            mock_safe_get.return_value.raise_for_status.return_value = None
            mock_safe_get.return_value.json.return_value = {
                "token_endpoint": f"https://{token_host}/oauth2/token",
            }
            mock_safe_post.return_value.status_code = 200
            mock_safe_post.return_value.json.return_value = {"access_token": "downstream-token"}  # nosec B105
            self.assertEqual(_get_obo_token(server, "user-access-token"), "downstream-token")
        _, kwargs = mock_safe_post.call_args
        return kwargs["data"]

    def test_entra_host_uses_jwt_bearer_grant(self) -> None:
        data = self._exchange(
            "https://login.microsoftonline.com/tenant/v2.0/.well-known/openid-configuration",
            "login.microsoftonline.com",
        )
        self.assertEqual(data["grant_type"], "urn:ietf:params:oauth:grant-type:jwt-bearer")

    def test_entra_name_in_path_of_other_host_is_not_entra(self) -> None:
        data = self._exchange(
            "https://auth.example.com/login.microsoftonline.com/.well-known/openid-configuration",
            "auth.example.com",
        )
        self.assertNotEqual(data.get("grant_type"), "urn:ietf:params:oauth:grant-type:jwt-bearer")
        self.assertIn("subject_token", data)
