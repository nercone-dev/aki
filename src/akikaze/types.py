import soyokaze
from soyokaze import Response, WebSocketConnection
from typing import Any, Awaitable, Callable, Dict, Iterable, Mapping, MutableMapping, Optional, Tuple, Union

Scope = MutableMapping[str, Any]

class Request(soyokaze.Request):
    """A :class:`soyokaze.Request` with what Akikaze adds for one request.

    ``scope`` is free for middleware and dependencies to keep values in for
    the length of the request. ``path_params`` holds the percent-decoded
    values of the path template's parameters once a route matched.
    """

    def __init__(self, method: Union[soyokaze.Method, str], target: str, *, headers: Optional[Union[soyokaze.Headers, Mapping[str, Union[str, bytes]], Iterable[Tuple[str, Union[str, bytes]]]]] = None, body: soyokaze.Body = None, version: Optional[soyokaze.Version] = None, trailers: Optional[soyokaze.Headers] = None, compression: Optional[soyokaze.Compression] = None, scope: Optional[Scope] = None, path_params: Optional[Dict[str, str]] = None) -> None:
        super().__init__(method=method, target=target, headers=headers, body=body, version=version, trailers=trailers, compression=compression)
        self.scope: Scope = scope if scope is not None else {}
        self.path_params: Dict[str, str] = path_params if path_params is not None else {}

    @classmethod
    def of(cls, request: soyokaze.Request) -> "Request":
        """``request`` as an Akikaze request, sharing its headers and body.

        A request that already is one is returned as it is. Nothing is
        copied, so reading the body of either reads the same body.
        """
        if isinstance(request, cls):
            return request
        made = cls(request.method, request.target, body=request.body, version=request.version, trailers=request.trailers, compression=request.compression)
        made.headers = request.headers
        made.connection_id = request.connection_id
        made.client = request.client
        made.message = request.message
        made.security = request.security
        return made

Handler = Callable[[Request], Awaitable[Response]]
WebSocketHandler = Callable[[WebSocketConnection, Request], Awaitable[None]]

Middleware = Callable[[Request, Handler], Awaitable[Response]]
