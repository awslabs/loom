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
"""
from __future__ import annotations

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


def public_error_message(exc: BaseException, reference: str | None = None) -> str:
    """A description of `exc` that is safe to return to the caller who triggered it.

    `redacted_error` removes known secret values; this answers a different
    question, which is what an API caller may see at all. `str(exc)` of an
    arbitrary exception can carry internal hostnames, SQL, file paths or, for
    botocore, the raw response with its HTTP headers, and none of that is
    meant for the caller. An AWS `ClientError` is the exception here: its
    error code and message are the service's own client-facing text, and are
    what tells a user why their agent runtime refused the call. Everything
    else becomes a generic message carrying `reference`, so the full error
    can be found in the server log.
    """
    from botocore.exceptions import ClientError

    if isinstance(exc, ClientError):
        error = exc.response.get("Error", {}) if isinstance(exc.response, dict) else {}
        code = error.get("Code") or "ClientError"
        message = error.get("Message")
        return f"{code}: {message}" if message else code
    suffix = f" (reference {reference})" if reference else ""
    return f"internal error{suffix}; see the server logs for details"
