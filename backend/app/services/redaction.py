"""Scrubbing secret values out of error messages before they are logged.

AWS APIs frequently echo an offending parameter back in a validation error —
the `Value 'xxx' at 'clientSecret' failed to satisfy constraint ...` form is
common across services. So an exception raised by a call whose *request body*
carried a secret can itself contain that secret, and every caller that logs
the exception then writes it to CloudWatch.

A sweep of this codebase found 20 such sites: `logger.*(..., e)` inside an
`except` whose `try` had just passed a secret to `store_secret`,
`create_oauth2_credential_provider`, `create_api_key_credential_provider` or
similar. Fixing them individually would mean threading the secret value into
20 log statements and getting it right again every time someone adds a 21st.

So the scrub happens at the source instead: the module that *sends* the secret
is the one that knows what to remove, and it re-raises a sanitized error.
Everything downstream is then safe by construction, whatever it logs.

Whether AWS actually echoes these particular values is unverified — it is not
something to find out from a production log.

The second half of the module answers a different question: what an API
caller may see about a failure (`public_error_message`, `caller_error_detail`,
`CallerSafeError`). See SPECIFICATIONS.md, "API errors don't echo exception
text".
"""
from __future__ import annotations

import json
import logging
import re
import uuid

REDACTED = "<redacted>"

# Below this length a "secret" is more likely to be a common substring that
# appears in the message for unrelated reasons, and replacing it would mangle
# the diagnostic without protecting anything meaningful.
_MIN_REDACTABLE = 6


def redact(text: str, *secrets: str | None) -> str:
    """Replace each secret value in `text`."""
    for value in secrets:
        if value and len(value) >= _MIN_REDACTABLE:
            text = text.replace(value, REDACTED)
    return text


def redacted_error(exc: BaseException, *secrets: str | None) -> str:
    """`str(exc)` with the given secret values removed.

    Use when re-raising, not when logging: raising a new exception whose
    message is this, with `from None`, is what keeps the original — and its
    traceback, which `exc_info=True` would render — from carrying the value
    onward.
    """
    return redact(str(exc), *secrets)


class CallerSafeError(Exception):
    """An exception whose message was written for the API caller.

    Raising one is a promise that `str(exc)` holds only text composed for
    the caller (their own input, field names, a fixed reason) and nothing
    taken from another exception. `public_error_message` passes these
    through verbatim; anything else is reduced to a generic message. Mix it
    into an existing base (`class X(CallerSafeError, ValueError)`) so
    existing `except` clauses keep matching.
    """


class CallerSafeValueError(CallerSafeError, ValueError):
    """A `ValueError` whose message was written for the API caller, such as a
    refusal to send credentials to an untrusted token endpoint."""


# An OAuth error code from a token endpoint's JSON body (RFC 6749 §5.2:
# `invalid_grant`, `invalid_client`, ...). Only a value of this shape is
# echoed; the rest of the body, including `error_description`, is not.
_OAUTH_ERROR_CODE = re.compile(r"^[a-z_]{1,64}$")


def fetch_failure_reason(exc: BaseException) -> str:
    """A caller-safe reason for a failed outbound HTTP fetch, without the exception text.

    `str()` of a connection error or an SSRF block can name the internal
    address a host resolved to, so only the kind of failure is described.
    """
    import httpx

    from app.services.net_guard import SSRFBlockedError

    if isinstance(exc, SSRFBlockedError):
        # Fixed text even though the message is caller-safe: a fetch reason
        # says what kind of failure it was, not which policy rule refused it.
        return "the address is not allowed by the outbound network policy"
    if isinstance(exc, CallerSafeError):
        return str(exc)
    if isinstance(exc, httpx.HTTPStatusError):
        reason = f"the server returned HTTP {exc.response.status_code}"
        try:
            code = exc.response.json().get("error")
        except (ValueError, AttributeError):
            code = None
        if isinstance(code, str) and _OAUTH_ERROR_CODE.match(code):
            reason += f" ({code})"
        return reason
    if isinstance(exc, httpx.TimeoutException):
        return "the request timed out"
    if isinstance(exc, (json.JSONDecodeError, UnicodeDecodeError)):
        return "the response was not valid JSON"
    return "the server could not be reached"


# Shapes of the identifiers that may be lifted out of an AWS or botocore error
# message. Anything that doesn't match exactly is dropped, never truncated.
_AWS_ERROR_CODE = re.compile(r"^[A-Za-z0-9_.:-]{1,128}$")
_PARAM_NAME = re.compile(r"^[A-Za-z0-9_.\[\]-]{1,128}$")

# AWS's standard server-side validation message quotes the rejected value:
#   1 validation error detected: Value 'xyz' at 'clientSecret' failed to
#   satisfy constraint: Member must have length less than or equal to 2048
# Only the parameter path after " at '" is kept. Because the value comes
# first and may itself contain quotes, ` at '` or `failed to satisfy`, the
# path is accepted only when it is a plain identifier, so a fragment of a
# value can't pass for one.
_AWS_VALIDATION_ECHO = re.compile(r"\bValue\b.*\bat\b", re.DOTALL)
_AWS_VALIDATION_PATH = re.compile(r" at '([^']{1,128})' failed to satisfy constraint")
# Constraint wordings that are fixed schema text. Others (notably "must
# satisfy regular expression pattern: ...") are left out rather than parsed.
_AWS_SAFE_CONSTRAINT = re.compile(
    r"failed to satisfy constraint: (Member must (?:have length (?:less|greater) than or equal to \d+"
    r"|have value (?:less|greater) than or equal to \d+|not be null))"
)


def _aws_validation_message(message: str) -> str | None:
    """Rewrite an AWS validation message to its parameter paths, or None if it isn't one."""
    if not _AWS_VALIDATION_ECHO.search(message) or "failed to satisfy constraint" not in message:
        return None
    paths = [p for p in _AWS_VALIDATION_PATH.findall(message) if _PARAM_NAME.match(p)]
    constraints = sorted(set(_AWS_SAFE_CONSTRAINT.findall(message)))
    if not paths:
        return "a request parameter failed validation"
    text = f"invalid value for {', '.join(dict.fromkeys(paths))}"
    if len(paths) == 1 and len(constraints) == 1:
        text += f" ({constraints[0][0].lower()}{constraints[0][1:]})"
    return text


def public_aws_error(exc: BaseException) -> tuple[str, str | None]:
    """The caller-safe (code, message) of an AWS `ClientError`.

    For callers that format AWS errors their own way. The code is checked to
    be an identifier, and a validation message that quotes the rejected value
    is reduced to the parameter paths.
    """
    error = exc.response.get("Error", {}) if isinstance(getattr(exc, "response", None), dict) else {}
    code = error.get("Code")
    code = code if isinstance(code, str) and _AWS_ERROR_CODE.match(code) else "ClientError"
    message = error.get("Message")
    if not isinstance(message, str) or not message:
        return code, None
    return code, _aws_validation_message(message) or message


def _aws_client_error_message(exc: BaseException) -> str:
    code, message = public_aws_error(exc)
    return f"{code}: {message}" if message else code


# botocore's own errors (raised before or instead of an AWS response) name
# endpoint URLs, credential providers, profile names and, for
# ParamValidationError, the rejected parameter values. Each kind gets fixed
# text that says what to fix without any of that.
def _botocore_error_message(exc: BaseException) -> str | None:
    from botocore import exceptions as be

    if isinstance(exc, be.ParamValidationError):
        names = re.findall(r'(?:parameter(?: in input:)?) "?([^",:\s]+)"?', str(exc))
        names = [n for n in dict.fromkeys(names) if _PARAM_NAME.match(n)]
        return f"invalid request parameters ({', '.join(names)})" if names else "invalid request parameters"
    if isinstance(exc, (be.TokenRetrievalError, be.SSOError)):
        return "the Loom backend's AWS credentials have expired or could not be refreshed"
    if isinstance(exc, (be.NoCredentialsError, be.PartialCredentialsError, be.CredentialRetrievalError)):
        return "AWS credentials are not configured on the Loom backend"
    if isinstance(exc, (be.NoRegionError, be.InvalidRegionError)):
        return "no valid AWS region is configured on the Loom backend"
    if isinstance(exc, (be.ConnectTimeoutError, be.ReadTimeoutError)):
        return "the AWS request timed out"
    if isinstance(exc, (be.ConnectionError, be.HTTPClientError)):
        return "could not reach the AWS endpoint"
    return None


def public_error_message(exc: BaseException, reference: str | None = None) -> str:
    """A description of `exc` that is safe to return to the caller who triggered it.

    `redacted_error` removes known secret values; this answers a different
    question, which is what an API caller may see at all. `str(exc)` of an
    arbitrary exception can carry internal hostnames, SQL, file paths,
    request parameter values or, for botocore, the raw response with its
    HTTP headers, and none of that is meant for the caller. These kinds are
    described anyway:

    - a `CallerSafeError`, whose message was written for the caller;
    - an AWS `ClientError`: its error code and message are the service's own
      client-facing text, and are what tells a user why their agent runtime
      refused the call. A validation message that quotes the rejected value
      is reduced to the parameter paths;
    - a botocore error (no credentials, expired SSO token, no region,
      endpoint unreachable, timeout, invalid parameters), as fixed text;
    - an httpx failure, reduced to its kind by `fetch_failure_reason`.

    Everything else becomes a generic message carrying `reference`, so the
    full error can be found in the server log.
    """
    import httpx
    from botocore.exceptions import ClientError

    if isinstance(exc, CallerSafeError):
        return str(exc)
    if isinstance(exc, ClientError):
        return _aws_client_error_message(exc)
    if (botocore_message := _botocore_error_message(exc)) is not None:
        return botocore_message
    if isinstance(exc, httpx.HTTPError):
        return fetch_failure_reason(exc)
    suffix = f" (reference {reference})" if reference else ""
    return f"internal error{suffix}; see the server logs for details"


def caller_error_detail(
    exc: BaseException, prefix: str, log: logging.Logger, *, include_prefix: bool = True
) -> str:
    """Log `exc` in full under a new reference and return `"<prefix>: <public message>"`.

    For the `except Exception` handlers that turn a failure into an HTTP
    error: the caller gets `public_error_message(exc)` and the reference to
    quote, and the server log gets the full exception (with its traceback
    when it is an unexpected one). `include_prefix=False` returns the public
    message alone, for a caller that adds its own prefix.
    """
    reference = uuid.uuid4().hex[:12]
    public = public_error_message(exc, reference)
    unexpected = public.startswith("internal error")
    log.warning("%s (reference %s): %r", prefix, reference, exc, exc_info=exc if unexpected else None)
    return f"{prefix}: {public}" if include_prefix else public
