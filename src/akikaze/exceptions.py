from typing import Any, Dict, List, Mapping, Optional, Sequence, Tuple, Union

from soyokaze import CloseCode, Status

Location = Tuple[Union[str, int], ...]

class HTTPException(Exception):
    """Ends a request with ``status_code``.

    The default handler answers with ``{"detail": detail}`` as JSON and adds
    ``headers`` to the response. ``detail`` is the status code's reason
    phrase when it is not given. ``status_code`` is a final status, 200 to
    599: an interim (1xx) status cannot end a request (RFC 9110 §15.2).
    """

    def __init__(self, status_code: int, detail: Any = None, headers: Optional[Mapping[str, str]] = None) -> None:
        # Any: detail is whatever the caller wants sent as JSON.
        if not 200 <= status_code <= 599:
            raise ValueError(f"{status_code} is not a final status code")
        self.status_code: int = status_code
        self.detail: Any = detail if detail is not None else Status.reason(status_code)
        self.headers: Dict[str, str] = dict(headers) if headers is not None else {}
        super().__init__(status_code, self.detail)

class WebSocketException(Exception):
    """Ends a WebSocket by closing it with ``code`` and ``reason``.

    ``code`` is one Soyokaze can send, a :class:`soyokaze.CloseCode`;
    another raises :class:`ValueError` here rather than when closing.
    """

    def __init__(self, code: int = CloseCode.POLICY_VIOLATION, reason: str = "") -> None:
        self.code: int = int(CloseCode(code))
        self.reason: str = reason
        super().__init__(self.code, reason)

class Issue:
    """One reason a value was refused: where it was, what was wrong, and a
    machine-readable kind."""

    def __init__(self, location: Location, message: str, kind: str) -> None:
        self.location: Location = location
        self.message: str = message
        self.kind: str = kind

    def prefixed(self, *location: Union[str, int]) -> "Issue":
        """This issue with ``location`` put before its own location."""
        return Issue(tuple(location) + self.location, self.message, self.kind)

    def to_dict(self) -> Dict[str, Any]:
        # Any: the values are a list, and two strings.
        return {"loc": list(self.location), "msg": self.message, "type": self.kind}

    def __eq__(self, other: object) -> bool:
        if not isinstance(other, Issue):
            return NotImplemented
        return (self.location, self.message, self.kind) == (other.location, other.message, other.kind)

    def __repr__(self) -> str:
        return f"Issue({self.location!r}, {self.message!r}, {self.kind!r})"

class ValidationError(Exception):
    """A value did not fit the type it was converted to."""

    def __init__(self, issues: Sequence[Issue]) -> None:
        self.issues: List[Issue] = list(issues)
        super().__init__("; ".join(f"{'.'.join(str(part) for part in issue.location) or '(value)'}: {issue.message}" for issue in self.issues))

    @classmethod
    def single(cls, message: str, kind: str) -> "ValidationError":
        """A validation error with one issue at the value itself."""
        return cls([Issue((), message, kind)])

    def prefixed(self, *location: Union[str, int]) -> "ValidationError":
        """This error with ``location`` put before every issue's location."""
        return type(self)([issue.prefixed(*location) for issue in self.issues])

class RequestValidationError(ValidationError):
    """A request's parameters or body did not fit what the endpoint takes.

    The default handler answers ``422`` with ``{"detail": [...]}``, one
    entry per issue.
    """
