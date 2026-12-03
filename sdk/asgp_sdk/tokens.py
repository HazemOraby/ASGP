"""Intent tokens that can be renewed while an agent keeps running (ASGP-28).

An intent token expires after ``ASGP_INTENT_TOKEN_TTL_SECONDS``, and it goes stale when the user
changes the session's intent. Only the session owner can issue a new one
(``POST /api/v1/intents/sessions/{session_id}/token``), so an agent never renews its own token.
To let a long-running agent pick up the owner's new token without a restart, ``ToolGuard`` and
``ASGPClient`` accept a *token provider* as well as a fixed string. A provider is any callable
that returns the current token, and it is called once for every verification.
``IntentTokenFile`` is a provider that reads the token from a file.
"""

from collections.abc import Callable
from os import PathLike
from pathlib import Path

from asgp_sdk.exceptions import IntentTokenUnavailable

IntentTokenProvider = Callable[[], str | None]
IntentTokenSource = str | IntentTokenProvider | None
"""A fixed token, a callable that returns the current one, or ``None`` (no token)."""

INTENT_TOKEN_EXPIRED = "INTENT_TOKEN_EXPIRED"
INTENT_TOKEN_STALE = "INTENT_TOKEN_STALE"
INTENT_TOKEN_UNAVAILABLE = "INTENT_TOKEN_UNAVAILABLE"
"""The SDK could not read the token, so the call was not sent to ASGP."""

RENEWABLE_TOKEN_CODES = frozenset({INTENT_TOKEN_EXPIRED, INTENT_TOKEN_STALE})
"""Blocks that only a new token from the session owner can lift."""

TOKEN_RENEWAL_DETAILS = {
    INTENT_TOKEN_EXPIRED: (
        "The intent token for this session has expired, so ASGP blocks every tool call until "
        "it is renewed. This is not a policy decision. Tell the user that the session owner "
        "must issue a new intent token in ASGP and give it to this agent, then retry."
    ),
    INTENT_TOKEN_STALE: (
        "The user changed this session's intent, so the intent token no longer matches it and "
        "ASGP blocks every tool call. Tell the user that the session owner must issue a new "
        "intent token for the updated intent and give it to this agent, then retry."
    ),
    INTENT_TOKEN_UNAVAILABLE: (
        "The intent token could not be read (for example, the token file is missing or "
        "empty), so the call was not sent to ASGP and did not run. Tell the user to provide "
        "the session's intent token, then retry."
    ),
}


def resolve_intent_token(source: IntentTokenSource) -> str | None:
    """The token to send now. Raises ``IntentTokenUnavailable`` if the provider fails."""
    if source is None or isinstance(source, str):
        return source or None
    try:
        token = source()
    except IntentTokenUnavailable:
        raise
    except Exception as error:  # any provider failure means "no usable token": fail closed
        raise IntentTokenUnavailable(f"The intent token provider failed: {error}") from error
    if token is not None and not isinstance(token, str):
        raise IntentTokenUnavailable("The intent token provider did not return a string")
    return token or None


class IntentTokenFile:
    """A token provider that reads the intent token from a file on every call.

    The owner renews the token by replacing the file. The next tool call uses the new token, with
    no restart. Replace the file atomically (write a temporary file, then rename it over the old
    one) so that a call never reads a half-written token. A missing, unreadable or empty file
    raises ``IntentTokenUnavailable``, and ``ToolGuard`` turns that into a block
    (``INTENT_TOKEN_UNAVAILABLE``). The file is a secret: restrict its permissions.
    """

    def __init__(self, path: str | PathLike[str]) -> None:
        self.path = Path(path)

    def __call__(self) -> str:
        try:
            token = self.path.read_text(encoding="utf-8").strip()
        except (OSError, UnicodeDecodeError) as error:
            raise IntentTokenUnavailable(
                f"Cannot read the intent token file {self.path}: {error}"
            ) from error
        if not token:
            raise IntentTokenUnavailable(f"The intent token file {self.path} is empty")
        return token

    def __repr__(self) -> str:
        return f"IntentTokenFile({str(self.path)!r})"
