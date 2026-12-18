"""An AWS error must not carry a secret into the logs.

AWS validation errors commonly echo the offending parameter back —
`Value 'xxx' at 'clientSecret' failed to satisfy constraint ...` is a shape
that appears across services. So an exception raised by a call whose *request
body* held a secret can contain that secret, and any caller that logs the
exception writes it to CloudWatch.

An AST sweep of `app/` found 20 such sites: `logger.*(..., e)` inside an
`except` whose `try` had just passed a secret to `store_secret`,
`create_oauth2_credential_provider`, `create_api_key_credential_provider` or
similar. Rather than thread the secret value into 20 log statements — and get
it right again for the 21st — the scrub happens where the secret is sent:
`services/secrets.py` and `services/credential.py` re-raise a sanitized error,
so everything downstream is safe whatever it logs.

Whether AWS echoes these particular values is unverified. That is not a thing
to establish from a production log.
"""
import logging
import unittest
from unittest.mock import MagicMock, patch

from app.services.credential import (
    CredentialProviderError,
    create_api_key_credential_provider,
    create_oauth2_credential_provider,
)
from app.services.redaction import redact, redacted_error
from app.services.secrets import SecretWriteError, store_secret

SECRET = "SUPER-SECRET-CLIENT-VALUE"  # nosec B105 — the fake secret this module is about


class TestRedact(unittest.TestCase):
    def test_replaces_the_value(self) -> None:
        self.assertEqual("a <redacted> b", redact(f"a {SECRET} b", SECRET))

    def test_handles_none_and_empty(self) -> None:
        self.assertEqual("unchanged", redact("unchanged", None, ""))

    def test_leaves_short_values_alone(self) -> None:
        """A 3-character "secret" is more likely an incidental substring;
        replacing it would mangle the diagnostic without protecting anything."""
        self.assertEqual("the cat sat", redact("the cat sat", "cat"))

    def test_redacts_every_occurrence(self) -> None:
        out = redacted_error(Exception(f"{SECRET} and again {SECRET}"), SECRET)
        self.assertNotIn(SECRET, out)
        self.assertEqual(2, out.count("<redacted>"))


class _AwsEchoesTheValue(Exception):
    """Stands in for an AWS validation error that quotes the parameter."""


def _client_error(code: str, message: str) -> Exception:
    from botocore.exceptions import ClientError

    return ClientError({"Error": {"Code": code, "Message": message}}, "CreateSecret")


class TestStoreSecretScrubsItsError(unittest.TestCase):
    def setUp(self) -> None:
        logging.disable(logging.CRITICAL)
        self.addCleanup(logging.disable, logging.NOTSET)
        self.client = MagicMock()
        self.client.exceptions.ResourceExistsException = _AwsEchoesTheValue
        self.client.exceptions.InvalidRequestException = _AwsEchoesTheValue
        self.client.create_secret.side_effect = _client_error(
            "ValidationException", f"Value '{SECRET}' at 'secretString' failed to satisfy constraint"
        )
        p = patch("boto3.client", return_value=self.client)
        p.start()
        self.addCleanup(p.stop)

    def test_the_secret_is_not_in_the_message(self) -> None:
        with self.assertRaises(SecretWriteError) as ctx:
            store_secret("loom/mcp/1/oauth2-client-secret", SECRET, "us-east-1")
        self.assertNotIn(SECRET, str(ctx.exception))

    def test_the_original_exception_is_not_chained(self) -> None:
        """`raise ... from e` would keep the unscrubbed message reachable via
        __cause__, and exc_info=True would render it."""
        with self.assertRaises(SecretWriteError) as ctx:
            store_secret("loom/mcp/1/oauth2-client-secret", SECRET, "us-east-1")
        self.assertIsNone(ctx.exception.__cause__)
        self.assertNotIn(SECRET, repr(ctx.exception.__cause__))

    def test_the_aws_error_code_is_kept_for_diagnosis(self) -> None:
        """Scrubbing must not make the error useless. The AWS code is the
        useful part; the path is not, and every caller names the resource."""
        with self.assertRaises(SecretWriteError) as ctx:
            store_secret("loom/mcp/1/oauth2-client-secret", SECRET, "us-east-1")
        msg = str(ctx.exception)
        self.assertIn("ValidationException", msg)
        self.assertNotIn("loom/mcp/1", msg)

    def test_a_non_aws_error_is_not_passed_on(self) -> None:
        """The message reaches API callers. Only an AWS error's code and
        message are described; anything else, such as a connection error
        naming an internal endpoint, becomes a generic reason."""
        self.client.create_secret.side_effect = Exception("could not connect to vpce-0abc.internal:443")
        with self.assertRaises(SecretWriteError) as ctx:
            store_secret("loom/mcp/1/oauth2-client-secret", SECRET, "us-east-1")
        self.assertNotIn("vpce-0abc", str(ctx.exception))
        self.assertIn("see the server logs", str(ctx.exception))


class TestCredentialProviderScrubsItsError(unittest.TestCase):
    def setUp(self) -> None:
        logging.disable(logging.CRITICAL)
        self.addCleanup(logging.disable, logging.NOTSET)
        self.client = MagicMock()
        self.client.exceptions.ValidationException = _AwsEchoesTheValue
        p = patch("boto3.client", return_value=self.client)
        p.start()
        self.addCleanup(p.stop)
        sleep = patch("time.sleep")
        sleep.start()
        self.addCleanup(sleep.stop)
        trust = patch("app.services.credential.verify_trusted_oauth_discovery")
        trust.start()
        self.addCleanup(trust.stop)

    def test_oauth2_client_secret_is_scrubbed(self) -> None:
        self.client.create_oauth2_credential_provider.side_effect = Exception(
            f"ValidationException: Value '{SECRET}' at 'clientSecret' failed to satisfy constraint"
        )
        with self.assertRaises(CredentialProviderError) as ctx:
            create_oauth2_credential_provider(
                "loom-a-1-mcp-b", "cid", SECRET,
                "https://idp.example.com/.well-known/openid-configuration", "us-east-1",
            )
        self.assertNotIn(SECRET, str(ctx.exception))
        self.assertIsNone(ctx.exception.__cause__)
        self.assertIn("loom-a-1-mcp-b", str(ctx.exception))

    def test_api_key_is_scrubbed(self) -> None:
        self.client.create_api_key_credential_provider.side_effect = Exception(
            f"ValidationException: Value '{SECRET}' at 'apiKey' failed to satisfy constraint"
        )
        with self.assertRaises(CredentialProviderError) as ctx:
            create_api_key_credential_provider("loom-a-1-litellm-key", SECRET, "us-east-1")
        self.assertNotIn(SECRET, str(ctx.exception))
        self.assertIsNone(ctx.exception.__cause__)

    def test_nothing_logged_during_the_retries_contains_the_secret(self) -> None:
        """The retry loop logs the error once per attempt, so the scrub has to
        happen before the first log, not only at the final raise."""
        self.client.create_oauth2_credential_provider.side_effect = Exception(
            f"ValidationException: Value '{SECRET}' at 'clientSecret' failed to satisfy constraint"
        )
        logging.disable(logging.NOTSET)
        with self.assertLogs("app.services.credential", level="WARNING") as logs:
            with self.assertRaises(CredentialProviderError):
                create_oauth2_credential_provider(
                    "loom-a-1-mcp-b", "cid", SECRET,
                    "https://idp.example.com/.well-known/openid-configuration", "us-east-1",
                )
        joined = "\n".join(logs.output)
        self.assertNotIn(SECRET, joined)
        self.assertIn("<redacted>", joined)


if __name__ == "__main__":
    unittest.main()


class TestLogsDoNotContainSecretPaths(unittest.TestCase):
    """A log line should not look like a leaked credential.

    None of these paths *is* a secret — they are deterministic functions of a
    resource id and a secret kind. But a line reading `Failed to delete secret
    loom/mcp/42/oauth2-client-secret` costs a scanner finding and a security
    review every time it is read, and it tells an operator nothing that
    "the OAuth2 client secret for MCP server 42" does not. So the paths are
    out of the logs and the resource is named instead.
    """

    def test_kind_never_echoes_an_identifier(self) -> None:
        """The per-user paths end in the user's subject identifier, so taking
        the trailing segment would have swapped a credential locator for a
        user identifier. That was the first version of this helper."""
        from app.services.secrets import _kind

        cases = {
            "loom/mcp/42/oauth2-client-secret": "oauth2-client-secret",
            "loom/mcp/7/admin-api-key": "admin-api-key",
            "loom/authorizers/3/user-tokens/abc123sub": "user-tokens",
            "loom/mcp/srv/api-key/user-sub-xyz": "api-key",
            "loom/settings/litellm-master-key": "litellm-master-key",
            "loom/agents/5/cognito-client-secret": "cognito-client-secret",
        }
        for path, expected in cases.items():
            with self.subTest(path=path):
                self.assertEqual(expected, _kind(path))

    def test_unknown_shapes_degrade_rather_than_echo(self) -> None:
        from app.services.secrets import _kind

        self.assertEqual("secret", _kind("loom/something/new/opaque-id-9f3a"))

    def test_secret_write_failure_names_no_path(self) -> None:
        from app.services.secrets import SecretWriteError, store_secret

        logging.disable(logging.CRITICAL)
        self.addCleanup(logging.disable, logging.NOTSET)
        client = MagicMock()
        client.exceptions.ResourceExistsException = _AwsEchoesTheValue
        client.exceptions.InvalidRequestException = _AwsEchoesTheValue
        client.create_secret.side_effect = _client_error("AccessDeniedException", "nope")
        with patch("boto3.client", return_value=client):
            with self.assertRaises(SecretWriteError) as ctx:
                store_secret("loom/mcp/42/oauth2-client-secret", SECRET, "us-east-1")
        msg = str(ctx.exception)
        self.assertNotIn("loom/mcp/42", msg)
        self.assertIn("AccessDeniedException", msg, "the AWS code must survive")

    def test_no_log_call_passes_a_secret_path_builder(self) -> None:
        """Structural: nothing may hand a secret-name helper to a logger."""
        import ast
        import pathlib

        builders = {
            "admin_api_key_secret_name", "legacy_admin_api_key_secret_name",
            "user_api_key_secret_name", "oauth2_client_secret_name",
            "secret_name_for", "_secret_name", "credential_provider_name",
        }
        roots = [pathlib.Path("app"), pathlib.Path("scripts")]
        offenders = []
        for root in roots:
            for path in sorted(root.rglob("*.py")):
                for node in ast.walk(ast.parse(path.read_text())):
                    if not isinstance(node, ast.Call):
                        continue
                    if getattr(node.func, "attr", None) not in {
                        "info", "warning", "error", "exception", "debug", "critical"
                    }:
                        continue
                    for arg in node.args:
                        for sub in ast.walk(arg):
                            if isinstance(sub, ast.Call):
                                nm = (sub.func.id if isinstance(sub.func, ast.Name)
                                      else getattr(sub.func, "attr", None))
                                if nm in builders:
                                    offenders.append(f"{path}:{node.lineno} -> {nm}()")
        self.assertEqual(
            [], offenders,
            "A secret path is being logged. Name the resource instead:\n  "
            + "\n  ".join(offenders),
        )


class TestPublicErrorMessage(unittest.TestCase):
    """public_error_message: what an API caller may see about a failure."""

    def test_client_error_keeps_aws_code_and_message_only(self) -> None:
        from botocore.exceptions import ClientError

        from app.services.redaction import public_error_message

        exc = ClientError(
            {
                "Error": {"Code": "ValidationException", "Message": "Runtime is not ready"},
                "ResponseMetadata": {"HTTPHeaders": {"x-amzn-requestid": "internal-request-id"}},
            },
            "InvokeAgentRuntime",
        )
        message = public_error_message(exc, reference="inv-1")
        self.assertEqual(message, "ValidationException: Runtime is not ready")
        self.assertNotIn("internal-request-id", message)

    def test_other_exceptions_are_generic_with_reference(self) -> None:
        from app.services.redaction import public_error_message

        exc = RuntimeError("could not connect to db-primary.internal (10.0.3.7:5432)")
        message = public_error_message(exc, reference="inv-1")
        self.assertNotIn("10.0.3.7", message)
        self.assertNotIn("db-primary.internal", message)
        self.assertIn("inv-1", message)

    def test_caller_safe_errors_pass_through(self) -> None:
        from app.services.redaction import CallerSafeValueError, public_error_message

        exc = CallerSafeValueError("Refusing to send credentials to untrusted token endpoint 'https://x'")
        self.assertEqual(public_error_message(exc), str(exc))

    def test_http_status_error_keeps_status_and_oauth_code_only(self) -> None:
        import httpx

        from app.services.redaction import public_error_message

        request = httpx.Request("POST", "https://idp.internal.example/oauth2/token")
        response = httpx.Response(
            400, request=request,
            json={"error": "invalid_grant", "error_description": "code issued to 10.0.3.7 expired"},
        )
        exc = httpx.HTTPStatusError("400 Bad Request", request=request, response=response)
        message = public_error_message(exc)
        self.assertEqual(message, "the server returned HTTP 400 (invalid_grant)")

    def test_http_status_error_ignores_an_error_field_that_is_not_an_oauth_code(self) -> None:
        import httpx

        from app.services.redaction import public_error_message

        request = httpx.Request("POST", "https://idp.example/token")
        response = httpx.Response(500, request=request, json={"error": "Traceback: db-primary.internal down"})
        exc = httpx.HTTPStatusError("500", request=request, response=response)
        self.assertEqual(public_error_message(exc), "the server returned HTTP 500")

    def test_httpx_connection_errors_are_reduced_to_their_kind(self) -> None:
        import httpx

        from app.services.redaction import public_error_message

        self.assertEqual(public_error_message(httpx.ReadTimeout("timed out")), "the request timed out")
        self.assertEqual(
            public_error_message(httpx.ConnectError("[Errno 61] connect to 10.0.3.7:443 refused")),
            "the server could not be reached",
        )


class TestNoParameterValuesReachTheCaller(unittest.TestCase):
    """Request parameter values (which can be secrets) never appear in what a
    caller sees, from AWS's validation messages or from botocore's own errors."""

    VALUE = "SUPER-SECRET-CLIENT-VALUE"  # nosec B105 — fake value under test

    def _client_error(self, code: str, message: str) -> Exception:
        from botocore.exceptions import ClientError

        return ClientError({"Error": {"Code": code, "Message": message}}, "CreateOauth2CredentialProvider")

    def test_aws_validation_echo_keeps_the_path_and_drops_the_value(self) -> None:
        from app.services.redaction import public_error_message

        exc = self._client_error(
            "ValidationException",
            f"1 validation error detected: Value '{self.VALUE}' at "
            "'oauth2ProviderConfigInput.customOauth2ProviderConfig.clientSecret' failed to satisfy "
            "constraint: Member must have length less than or equal to 2048",
        )
        self.assertEqual(
            public_error_message(exc),
            "ValidationException: invalid value for "
            "oauth2ProviderConfigInput.customOauth2ProviderConfig.clientSecret "
            "(member must have length less than or equal to 2048)",
        )

    def test_several_validation_errors_list_every_path(self) -> None:
        from app.services.redaction import public_error_message

        exc = self._client_error(
            "ValidationException",
            f"2 validation errors detected: Value '{self.VALUE}' at 'clientSecret' failed to satisfy "
            "constraint: Member must satisfy regular expression pattern: [a-z]+; Value null at 'name' "
            "failed to satisfy constraint: Member must not be null",
        )
        message = public_error_message(exc)
        self.assertEqual(message, "ValidationException: invalid value for clientSecret, name")
        self.assertNotIn(self.VALUE, message)

    def test_a_value_that_imitates_the_message_format_does_not_get_through(self) -> None:
        """The value comes first and is attacker-shaped: it may contain quotes,
        ` at '` and `failed to satisfy constraint` itself."""
        from app.services.redaction import public_error_message

        tricky = f"x' at '{self.VALUE} leaked' failed to satisfy constraint: y"
        exc = self._client_error(
            "ValidationException",
            f"1 validation error detected: Value '{tricky}' at 'clientSecret' failed to satisfy "
            "constraint: Member must not be null",
        )
        message = public_error_message(exc)
        self.assertNotIn(self.VALUE, message)
        self.assertNotIn("leaked", message)

    def test_an_unrecognised_error_code_is_not_echoed(self) -> None:
        from app.services.redaction import public_error_message

        exc = self._client_error(f"Weird {self.VALUE} code", "boom")
        self.assertTrue(public_error_message(exc).startswith("ClientError: "))

    def test_ordinary_aws_messages_are_kept(self) -> None:
        from app.services.redaction import public_error_message

        exc = self._client_error("AccessDeniedException", "User is not authorized to perform: logs:GetLogEvents")
        self.assertEqual(
            public_error_message(exc), "AccessDeniedException: User is not authorized to perform: logs:GetLogEvents"
        )

    def test_param_validation_error_names_parameters_only(self) -> None:
        from botocore.exceptions import ParamValidationError

        from app.services.redaction import public_error_message

        exc = ParamValidationError(report=(
            'Unknown parameter in input: "Bogus", must be one of: Name, SecretString\n'
            f"Invalid type for parameter SecretString, value: {self.VALUE}, type: <class 'int'>, "
            "valid types: <class 'str'>"
        ))
        message = public_error_message(exc)
        self.assertEqual(message, "invalid request parameters (Bogus, SecretString)")
        self.assertNotIn(self.VALUE, message)

    def test_botocore_errors_become_fixed_text(self) -> None:
        from botocore import exceptions as be

        from app.services.redaction import public_error_message

        cases = {
            be.NoCredentialsError(): "AWS credentials are not configured on the Loom backend",
            be.CredentialRetrievalError(provider="container-role", error_msg="169.254.170.2 refused"):
                "AWS credentials are not configured on the Loom backend",
            be.TokenRetrievalError(provider="sso", error_msg="profile loom-admin expired"):
                "the Loom backend's AWS credentials have expired or could not be refreshed",
            be.UnauthorizedSSOTokenError(): "the Loom backend's AWS credentials have expired or could not be refreshed",
            be.NoRegionError(): "no valid AWS region is configured on the Loom backend",
            be.EndpointConnectionError(endpoint_url="https://vpce-0abc.bedrock-agentcore.internal"):
                "could not reach the AWS endpoint",
            be.ReadTimeoutError(endpoint_url="https://vpce-0abc.internal"): "the AWS request timed out",
            be.ConnectTimeoutError(endpoint_url="https://vpce-0abc.internal"): "the AWS request timed out",
        }
        for exc, expected in cases.items():
            with self.subTest(type(exc).__name__):
                self.assertEqual(public_error_message(exc), expected)

    def test_unclassified_botocore_errors_are_generic(self) -> None:
        from botocore.exceptions import DataNotFoundError

        from app.services.redaction import public_error_message

        message = public_error_message(DataNotFoundError(data_path="/srv/loom/.venv/botocore/data"), "ref-1")
        self.assertNotIn("/srv/loom", message)
        self.assertIn("ref-1", message)

    def test_secret_write_failure_drops_the_echoed_value_and_redacts(self) -> None:
        """store_secret both reduces the validation echo and redacts the value."""
        client = MagicMock()
        client.exceptions.ResourceExistsException = _AwsEchoesTheValue
        client.exceptions.InvalidRequestException = _AwsEchoesTheValue
        client.create_secret.side_effect = self._client_error(
            "ValidationException",
            f"1 validation error detected: Value '{self.VALUE}' at 'secretString' failed to satisfy constraint: "
            "Member must have length less than or equal to 65536",
        )
        logging.disable(logging.CRITICAL)
        self.addCleanup(logging.disable, logging.NOTSET)
        with patch("boto3.client", return_value=client):
            with self.assertRaises(SecretWriteError) as ctx:
                store_secret("loom/mcp/1/oauth2-client-secret", self.VALUE, "us-east-1")
        self.assertEqual(
            str(ctx.exception),
            "Could not write the secret: ValidationException: invalid value for secretString "
            "(member must have length less than or equal to 65536)",
        )

class TestCallerErrorDetail(unittest.TestCase):
    """caller_error_detail: log the full error, return the public form."""

    def test_returns_prefix_and_reference_and_logs_the_full_error(self) -> None:
        from app.services.redaction import caller_error_detail

        log = logging.getLogger("test.caller_error_detail")
        exc = RuntimeError("could not connect to db-primary.internal")
        with self.assertLogs(log, level="WARNING") as logs:
            detail = caller_error_detail(exc, "Failed to list log streams", log)
        self.assertTrue(detail.startswith("Failed to list log streams: internal error (reference "), detail)
        self.assertNotIn("db-primary.internal", detail)
        reference = detail.split("(reference ")[1].split(")")[0]
        self.assertIn(reference, logs.output[0])
        self.assertIn("db-primary.internal", logs.output[0])

    def test_include_prefix_false_returns_the_public_message_alone(self) -> None:
        from app.services.redaction import caller_error_detail

        log = logging.getLogger("test.caller_error_detail")
        with self.assertLogs(log, level="WARNING"):
            detail = caller_error_detail(RuntimeError("x"), "Failed to invoke agent", log, include_prefix=False)
        self.assertTrue(detail.startswith("internal error (reference "), detail)


class TestErrorSinksDoNotEchoExceptions(unittest.TestCase):
    """Paths that used to return `str(e)` of an arbitrary exception to the caller."""

    INTERNAL = "connect to db-primary.internal (10.0.3.7:443) refused"

    def setUp(self) -> None:
        logging.disable(logging.CRITICAL)
        self.addCleanup(logging.disable, logging.NOTSET)

    def test_websocket_invocation_error_frame(self) -> None:
        """invoke_agent_ws yields this frame and the router forwards it as is."""
        import asyncio

        from app.services.agentcore import invoke_agent_ws

        async def first_event() -> dict:
            gen = invoke_agent_ws(
                arn="arn:aws:bedrock-agentcore:us-east-1:123456789012:runtime/rt-1",
                qualifier="DEFAULT", session_id="s" * 33, prompt="hi", region="us-east-1",
            )
            return await gen.__anext__()

        with patch("websockets.connect", side_effect=OSError(self.INTERNAL)):
            event = asyncio.run(first_event())
        self.assertEqual(event["type"], "error")
        self.assertNotIn("10.0.3.7", event["content"])
        self.assertIn("reference", event["content"])

    def test_a2a_connection_test_message(self) -> None:
        from app.services.a2a import test_a2a_connection

        agent = MagicMock(base_url="https://agent.example.com")
        with patch("app.services.a2a._build_headers", return_value={}), \
                patch("app.services.a2a.fetch_agent_card", side_effect=RuntimeError(self.INTERNAL)):
            result = test_a2a_connection(agent)
        self.assertFalse(result["success"])
        self.assertTrue(result["message"].startswith("Connection failed: internal error"), result["message"])
        self.assertNotIn("10.0.3.7", result["message"])

    def test_agent_card_fetch_failure_reason(self) -> None:
        from app.services.a2a import fetch_agent_card

        with patch("app.services.a2a.guarded_get", side_effect=RuntimeError(self.INTERNAL)):
            with self.assertRaises(ValueError) as ctx:
                fetch_agent_card("https://agent.example.com")
        self.assertNotIn("10.0.3.7", str(ctx.exception))
        self.assertIn("the server could not be reached", str(ctx.exception))
