import contextlib
from typing import Any, Callable, Dict, FrozenSet, Iterable, List, Optional, Sequence, Tuple, Union

import soyokaze
from soyokaze import JSONResponse, Response, WebSocketConnection

from .convert import Encoder
from .dependant import Dependant, RequestContext
from .params import Depends
from .pattern import PathPattern, Segments
from .types import Request

Endpoint = Callable[..., Any]
"""An endpoint: any callable whose parameters :class:`Dependant` can read."""

ResponseClass = Callable[..., Response]
"""What turns an endpoint's return value into a response: called with the
value and ``status_code=``, as :class:`soyokaze.JSONResponse` and the other
ready-made responses are."""

class Route:
    """An HTTP endpoint at a path template, for some methods.

    ``methods`` defaults to ``GET``; a route for ``GET`` answers ``HEAD``
    too (RFC 9110 §9.3.2). Methods are written as they are on the wire
    (``"POST"``); see :meth:`method_name`.

    What the endpoint returns becomes the response: a
    :class:`soyokaze.Response` is sent as it is; anything else is passed to
    ``response_class`` with ``status_code``, which by default sends it as
    JSON (see :class:`Encoder`). For a status that has no content (``1xx``,
    ``204``, ``304``) an empty response is sent instead.

    ``dependencies`` run before the endpoint, for what they check or set
    up; their results are not passed to it.
    """

    def __init__(self, path: str, callback: Endpoint, *, methods: Optional[Iterable[Union[soyokaze.Method, str]]] = None, status_code: int = 200, response_class: Optional[ResponseClass] = None, dependencies: Sequence[Depends] = (), name: Optional[str] = None) -> None:
        self.path: str = path
        self.pattern: PathPattern = PathPattern(path)
        self.callback: Endpoint = callback
        given = [Route.method_name(method) for method in methods] if methods is not None else ["GET"]
        if not given:
            raise ValueError(f"the route {path!r} has no methods")
        self.explicit_methods: FrozenSet[str] = frozenset(given)
        """The methods given, without the ``HEAD`` a ``GET`` route takes too."""
        if "GET" in given and "HEAD" not in given:
            given.append("HEAD")
        self.methods: FrozenSet[str] = frozenset(given)
        if not 200 <= status_code <= 599:
            raise ValueError(f"{status_code} is not a final status code")
        self.status_code: int = status_code
        self.response_class: Optional[ResponseClass] = response_class
        self.dependencies: List[Depends] = list(dependencies)
        self.name: str = name if name is not None else getattr(callback, "__name__", path)
        names = frozenset(self.pattern.names)
        self.dependant: Dependant = Dependant(callback, names)
        self.guards: List[Tuple[Dependant, bool]] = [(Route.guard(dependency, names), dependency.use_cache) for dependency in self.dependencies]
        dependants = [self.dependant] + [guard for guard, _ in self.guards]
        if any(dependant.uses_websocket() for dependant in dependants):
            raise TypeError(f"the HTTP route {path!r} cannot take a WebSocketConnection")
        sources = {field.source for dependant in dependants for field in dependant.all_fields()}
        if "body" in sources and "form" in sources:
            raise TypeError(f"the route {path!r} reads the body both as JSON and as a form")
        body = [field for dependant in dependants for field in dependant.all_fields() if field.source == "body"]
        self.embed: bool = len(body) > 1 or any(field.embed for field in body)

    @classmethod
    def method_name(cls, method: Union[soyokaze.Method, str]) -> str:
        """The name of ``method``, raising :class:`ValueError` for a name
        that is not a method Soyokaze serves. Names are case-sensitive
        (RFC 9110 §9.1), so ``"get"`` is refused rather than never matched."""
        if isinstance(method, soyokaze.Method):
            return method.as_str()
        parsed = soyokaze.Method.parse(method)
        if parsed is None:
            raise ValueError(f"{method!r} is not a method")
        return parsed.as_str()

    @classmethod
    def guard(cls, dependency: Depends, path_names: FrozenSet[str]) -> Dependant:
        if dependency.dependency is None:
            raise TypeError("a route's dependency names what to call")
        return Dependant(dependency.dependency, path_names)

    def with_prefix(self, prefix: str, dependencies: Sequence[Depends] = ()) -> "Route":
        """This route under ``prefix``, with ``dependencies`` run first."""
        return Route(prefix + self.path, self.callback, methods=self.explicit_methods, status_code=self.status_code, response_class=self.response_class, dependencies=[*dependencies, *self.dependencies], name=self.name)

    async def handle(self, request: Request, form_limits: Optional[soyokaze.MultipartLimits] = None, json_max_depth: int = RequestContext.JSON_MAX_DEPTH) -> Response:
        """Answers ``request``, whose ``path_params`` this route matched."""
        async with contextlib.AsyncExitStack() as stack:
            context = RequestContext(request, stack, embed=self.embed, form_limits=form_limits, json_max_depth=json_max_depth)
            for guard, use_cache in self.guards:
                await guard.resolve(context, use_cache)
            value = await self.dependant.solve(context)
            return self.respond(value)

    def respond(self, value: Any) -> Response:
        """The response that sends ``value``, what the endpoint returned."""
        if isinstance(value, Response):
            return value
        if self.status_code in (204, 304):
            return Response(self.status_code)
        if self.response_class is None or self.response_class is JSONResponse:
            return JSONResponse(Encoder.encodable(value), status_code=self.status_code)
        return self.response_class(value, status_code=self.status_code)

    def __repr__(self) -> str:
        return f"Route({self.path!r}, {sorted(self.methods)!r}, {self.name!r})"

class WebSocketRoute:
    """A WebSocket endpoint at a path template.

    The endpoint takes the socket as a parameter annotated
    :class:`soyokaze.WebSocketConnection`, and any other parameter as an
    HTTP endpoint does, read from the request that opened the socket.
    """

    def __init__(self, path: str, callback: Endpoint, *, dependencies: Sequence[Depends] = (), name: Optional[str] = None) -> None:
        self.path: str = path
        self.pattern: PathPattern = PathPattern(path)
        self.callback: Endpoint = callback
        self.dependencies: List[Depends] = list(dependencies)
        self.name: str = name if name is not None else getattr(callback, "__name__", path)
        names = frozenset(self.pattern.names)
        self.dependant: Dependant = Dependant(callback, names)
        self.guards: List[Tuple[Dependant, bool]] = [(Route.guard(dependency, names), dependency.use_cache) for dependency in self.dependencies]
        for dependant in [self.dependant] + [guard for guard, _ in self.guards]:
            if any(field.source in ("body", "form") for field in dependant.all_fields()):
                raise TypeError(f"the WebSocket route {path!r} has no body to read")

    def with_prefix(self, prefix: str, dependencies: Sequence[Depends] = ()) -> "WebSocketRoute":
        """This route under ``prefix``, with ``dependencies`` run first."""
        return WebSocketRoute(prefix + self.path, self.callback, dependencies=[*dependencies, *self.dependencies], name=self.name)

    async def handle(self, websocket: WebSocketConnection, request: Request) -> None:
        """Runs the endpoint for ``websocket``, opened by ``request``."""
        async with contextlib.AsyncExitStack() as stack:
            context = RequestContext(request, stack, websocket=websocket)
            for guard, use_cache in self.guards:
                await guard.resolve(context, use_cache)
            await self.dependant.solve(context)

    def __repr__(self) -> str:
        return f"WebSocketRoute({self.path!r}, {self.name!r})"

class Router:
    """A set of routes, matched against a request's path and method.

    A route whose template has no parameters is found by a dictionary
    lookup, before any with parameters; those are tried in the order they
    were added. So ``/users/me`` is matched by its own route even when
    ``/users/{id}`` was added first.

    ``prefix`` is put before the path of every route added, and
    ``dependencies`` run before each of their endpoints.
    """

    def __init__(self, *, prefix: str = "", dependencies: Sequence[Depends] = ()) -> None:
        if prefix and (not prefix.startswith("/") or prefix.endswith("/")):
            raise ValueError(f"a prefix starts with '/' and does not end with one: {prefix!r}")
        self.prefix: str = prefix
        self.dependencies: List[Depends] = list(dependencies)
        self.routes: List[Route] = []
        self.websocket_routes: List[WebSocketRoute] = []
        self.static: Dict[Segments, List[Route]] = {}
        self.dynamic: List[Route] = []
        self.static_websockets: Dict[Segments, WebSocketRoute] = {}
        self.dynamic_websockets: List[WebSocketRoute] = []

    def add(self, route: Route) -> Route:
        """Adds ``route`` as it is, without this router's prefix."""
        self.routes.append(route)
        if route.pattern.is_static():
            self.static.setdefault(route.pattern.key(), []).append(route)
        else:
            self.dynamic.append(route)
        return route

    def add_websocket_route(self, route: WebSocketRoute) -> WebSocketRoute:
        """Adds ``route`` as it is, without this router's prefix."""
        self.websocket_routes.append(route)
        if route.pattern.is_static():
            self.static_websockets.setdefault(route.pattern.key(), route)
        else:
            self.dynamic_websockets.append(route)
        return route

    def add_route(self, path: str, *, callback: Endpoint, methods: Optional[List[Union[soyokaze.Method, str]]] = None, status_code: int = 200, response_class: Optional[ResponseClass] = None, dependencies: Sequence[Depends] = (), name: Optional[str] = None) -> Endpoint:
        """Serves ``callback`` at ``path`` for ``methods`` (``GET`` by default)."""
        self.add(Route(self.prefix + path, callback, methods=methods, status_code=status_code, response_class=response_class, dependencies=[*self.dependencies, *dependencies], name=name))
        return callback

    def route(self, path: str, *, methods: Optional[List[Union[soyokaze.Method, str]]] = None, status_code: int = 200, response_class: Optional[ResponseClass] = None, dependencies: Sequence[Depends] = (), name: Optional[str] = None) -> Callable[[Endpoint], Endpoint]:
        """A decorator form of :meth:`add_route`."""
        def decorator(callback: Endpoint) -> Endpoint:
            return self.add_route(path, callback=callback, methods=methods, status_code=status_code, response_class=response_class, dependencies=dependencies, name=name)
        return decorator

    def get(self, path: str, *, status_code: int = 200, response_class: Optional[ResponseClass] = None, dependencies: Sequence[Depends] = (), name: Optional[str] = None) -> Callable[[Endpoint], Endpoint]:
        return self.route(path, methods=["GET"], status_code=status_code, response_class=response_class, dependencies=dependencies, name=name)

    def post(self, path: str, *, status_code: int = 200, response_class: Optional[ResponseClass] = None, dependencies: Sequence[Depends] = (), name: Optional[str] = None) -> Callable[[Endpoint], Endpoint]:
        return self.route(path, methods=["POST"], status_code=status_code, response_class=response_class, dependencies=dependencies, name=name)

    def put(self, path: str, *, status_code: int = 200, response_class: Optional[ResponseClass] = None, dependencies: Sequence[Depends] = (), name: Optional[str] = None) -> Callable[[Endpoint], Endpoint]:
        return self.route(path, methods=["PUT"], status_code=status_code, response_class=response_class, dependencies=dependencies, name=name)

    def patch(self, path: str, *, status_code: int = 200, response_class: Optional[ResponseClass] = None, dependencies: Sequence[Depends] = (), name: Optional[str] = None) -> Callable[[Endpoint], Endpoint]:
        return self.route(path, methods=["PATCH"], status_code=status_code, response_class=response_class, dependencies=dependencies, name=name)

    def delete(self, path: str, *, status_code: int = 200, response_class: Optional[ResponseClass] = None, dependencies: Sequence[Depends] = (), name: Optional[str] = None) -> Callable[[Endpoint], Endpoint]:
        return self.route(path, methods=["DELETE"], status_code=status_code, response_class=response_class, dependencies=dependencies, name=name)

    def options(self, path: str, *, status_code: int = 200, response_class: Optional[ResponseClass] = None, dependencies: Sequence[Depends] = (), name: Optional[str] = None) -> Callable[[Endpoint], Endpoint]:
        return self.route(path, methods=["OPTIONS"], status_code=status_code, response_class=response_class, dependencies=dependencies, name=name)

    def head(self, path: str, *, status_code: int = 200, response_class: Optional[ResponseClass] = None, dependencies: Sequence[Depends] = (), name: Optional[str] = None) -> Callable[[Endpoint], Endpoint]:
        return self.route(path, methods=["HEAD"], status_code=status_code, response_class=response_class, dependencies=dependencies, name=name)

    def add_websocket(self, path: str, *, callback: Endpoint, dependencies: Sequence[Depends] = (), name: Optional[str] = None) -> Endpoint:
        """Serves WebSockets opened at ``path`` with ``callback``."""
        self.add_websocket_route(WebSocketRoute(self.prefix + path, callback, dependencies=[*self.dependencies, *dependencies], name=name))
        return callback

    def websocket(self, path: str, *, dependencies: Sequence[Depends] = (), name: Optional[str] = None) -> Callable[[Endpoint], Endpoint]:
        """A decorator form of :meth:`add_websocket`."""
        def decorator(callback: Endpoint) -> Endpoint:
            return self.add_websocket(path, callback=callback, dependencies=dependencies, name=name)
        return decorator

    def include_router(self, router: "Router", *, prefix: str = "", dependencies: Sequence[Depends] = ()) -> None:
        """Adds every route of ``router`` under this router's prefix and ``prefix``.

        The routes are copied, so routes added to ``router`` afterwards are
        not served here.
        """
        if prefix and (not prefix.startswith("/") or prefix.endswith("/")):
            raise ValueError(f"a prefix starts with '/' and does not end with one: {prefix!r}")
        extra = [*self.dependencies, *dependencies]
        for route in router.routes:
            self.add(route.with_prefix(self.prefix + prefix, extra))
        for websocket_route in router.websocket_routes:
            self.add_websocket_route(websocket_route.with_prefix(self.prefix + prefix, extra))

    def match(self, method: str, segments: Segments) -> Tuple[Optional[Route], Dict[str, str], FrozenSet[str]]:
        """The route for ``method`` at ``segments`` and its path parameters.

        When no route matches, the third item holds the methods the routes
        at the path take, empty when there are none (``404`` rather than
        ``405``).
        """
        allowed: FrozenSet[str] = frozenset()
        implicit: Optional[Tuple[Route, Dict[str, str]]] = None
        for route in self.static.get(segments, ()):
            if method in route.explicit_methods:
                return route, {}, frozenset()
            if method in route.methods and implicit is None:
                implicit = (route, {})
            allowed |= route.methods
        for route in self.dynamic:
            params = route.pattern.match(segments)
            if params is None:
                continue
            if method in route.explicit_methods:
                return route, params, frozenset()
            if method in route.methods and implicit is None:
                implicit = (route, params)
            allowed |= route.methods
        if implicit is not None:
            # The HEAD a GET route takes, when no route takes HEAD itself.
            return implicit[0], implicit[1], frozenset()
        return None, {}, allowed

    def match_websocket(self, segments: Segments) -> Tuple[Optional[WebSocketRoute], Dict[str, str]]:
        """The WebSocket route at ``segments`` and its path parameters."""
        route = self.static_websockets.get(segments)
        if route is not None:
            return route, {}
        for candidate in self.dynamic_websockets:
            params = candidate.pattern.match(segments)
            if params is not None:
                return candidate, params
        return None, {}
