"""Errors carry fixed messages, never server bodies, URLs, or credentials.

The one exception is a refusal's own short description (ServiceRefused), which the
app shows as MyQ wrote it; it is cleaned and bounded first.
"""


class MyQError(Exception):
    """Base protocol error."""


class CannotConnect(MyQError):
    """Network failure."""


class ServiceTimeout(CannotConnect):
    """A MyQ service did not answer within the network timeout."""


class SignalingFailed(CannotConnect):
    """The connection to Tend's camera service broke or timed out while video started."""


class CameraWakeFailed(CannotConnect):
    """Tend's video service could not wake the camera for live video or talkback."""


class NoVideo(CannotConnect):
    """A camera's video connection opened, but no video came over any way tried."""


class AuthenticationError(MyQError):
    """Sign-in failed, or MyQ ended the session; only a new sign-in can recover.

    Outside sign-in this is raised only when the token endpoint ends the session
    (invalid_grant or 401.102, as ip0/j.f91078u), never for a single 401 response.
    """


class SessionRenewalFailed(MyQError):
    """The token endpoint refused one renewal without ending the session.

    The app stays signed in after such a refusal (ip0/j.J0) and tries again later.
    """

    def __init__(self) -> None:
        super().__init__("MyQ did not renew the session this time; it will be retried")


class AccessDenied(MyQError):
    """Server policy or account permissions rejected the request."""


class RequestUnauthorized(AccessDenied):
    """A MyQ service answered 401 for one request; the session itself still works.

    As the app's authenticator (ft0/c1) gives up, this fails only that request.
    """

    def __init__(self) -> None:
        super().__init__("MyQ did not authorize this request (HTTP 401)")


class ApplicationVerificationError(AccessDenied):
    """MyQ's explicit application-authorization rejection."""

    def __init__(self) -> None:
        super().__init__("MyQ rejected application verification (401.122)")


class UnsupportedAuthStep(MyQError):
    """The server requires an unimplemented interactive or attestation step."""


class BrowserVerificationRequired(UnsupportedAuthStep):
    """The response is a browser challenge, not a normal API quota response."""

    def __init__(self) -> None:
        super().__init__(
            "MyQ requires browser verification; an HTTP form client cannot complete it"
        )


class ProtocolError(MyQError):
    """Response differs from the observed protocol."""


class ServiceRefused(ProtocolError):
    """A MyQ service answered 4xx (other than 401, 403 and 429).

    The app shows the answer's ``description`` with its sub-code, the ``code`` after
    its first four characters (400.302 shows 302) (pt0/k). Only those two are kept.
    """

    def __init__(self, status: int, description: str | None = None, code: str | None = None):
        self.status = status
        self.description = description
        self.code = code
        if description:
            message = description
            if code and code not in description:
                message += f" ({code})"
        else:
            message = f"Unexpected MyQ HTTP status {status}"
        super().__init__(message)


class AppCheckError(ProtocolError):
    """Local proof acquisition failed before an OAuth request was sent."""

    reason = "unavailable"


class AppCheckUnavailable(AppCheckError):
    def __init__(self) -> None:
        super().__init__("A current MyQ App Check token source is unavailable")


class AppCheckNotConfigured(AppCheckUnavailable):
    """The private Firebase registration file has not been installed."""

    reason = "not_configured"


class AppCheckConfigUnreadable(AppCheckUnavailable):
    """Home Assistant cannot read the private Firebase registration file."""

    reason = "config_unreadable"


class AppCheckExpired(AppCheckError):
    reason = "expired"

    def __init__(self) -> None:
        super().__init__("App Check proof needs more than five minutes of remaining validity")


class AppCheckInvalid(AppCheckError):
    reason = "invalid"

    def __init__(self) -> None:
        super().__init__("App Check configuration or proof is invalid")


class AppCheckConfigInvalid(AppCheckInvalid):
    """The private registration file has invalid content or is not a regular file."""

    reason = "config_invalid"


class AppCheckIntegrityError(AppCheckError):
    reason = "integrity"

    def __init__(self) -> None:
        super().__init__("The app verification provider rejected the request")


class CommandRejected(MyQError):
    """Device capabilities or safety flags prohibit the action."""


class CommandUncertain(MyQError):
    """Command may have reached the server; never automatically replay it."""


class RateLimited(MyQError):
    """Service requested a cooldown."""

    def __init__(self, retry_after: float = 60, *, server_retry_after: bool = False) -> None:
        super().__init__("MyQ returned HTTP 429; no automatic retry was sent")
        self.retry_after = retry_after
        self.server_retry_after = server_retry_after
        # Set once a ServiceBackoff has recorded this 429, so the layers that both
        # see it (transport, then Client._send) do not count the same 429 twice.
        self.recorded = False


def refused(error: MyQError) -> bool:
    """Whether the service refused this request itself, so sending it again soon is futile.

    A network failure, a rate limit and a session-level failure (a renewal the token
    endpoint refused, app verification, sign-in) are not: they say nothing about the
    request, and the next attempt may succeed.
    """
    return isinstance(error, (AccessDenied, ProtocolError, CommandRejected)) and not isinstance(
        error, (ApplicationVerificationError, AppCheckError)
    )
