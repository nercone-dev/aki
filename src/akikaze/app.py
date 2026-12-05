import asyncio
import contextlib
import signal
import sys
from typing import Any, AsyncContextManager, Awaitable, Callable, Dict, List, Optional, Sequence, Type, Union

import soyokaze
from soyokaze import CloseCode, JSONResponse, Port, Response, ServerConfig, WebSocketConnection
from soyokaze.forwarded import TrustedProxies

from .bind import Bind, Inherited
from .dependant import RequestContext
from .exceptions import HTTPException, RequestValidationError, WebSocketException
from .params import Depends
from .pattern import PathPattern
from .routing import Router
from .serving import Serving
from .types import Handler, Middleware, Request

ExceptionHandler = Callable[[Request, Any], Awaitable[Response]]
"""Turns an exception raised while answering a request into the response."""
# Any: each handler takes the exception class it is registered for.

Lifespan = Callable[["Akikaze"], AsyncContextManager[None]]
"""Runs around serving: what comes before its ``yield`` before the server
starts, and what comes after once it has stopped."""

class Akikaze(Router, soyokaze.Handler):
    """A web application: routes, middleware and exception handlers, served
    by Soyokaze.

    Pass it to :meth:`soyokaze.Server.serve` like any handler, or run it with
    :meth:`serve`, :meth:`run` or the ``akikaze`` command.

    ``dependencies`` run before every endpoint. ``websocket_any_origin`` is
    Soyokaze's switch: ``False`` refuses WebSocket handshakes from pages on
    other hosts. ``form_limits`` bound the forms read for :class:`Form`
    parameters. ``json_max_depth`` is how deeply a JSON body may nest arrays
    and objects; a deeper one is answered ``422``. ``trusted_proxies`` are
    the reverse proxies whose forwarding fields :meth:`Request.remote`
    believes; ``None`` believes none.
    """

    def __init__(self, *, dependencies: Sequence[Depends] = (), lifespan: Optional[Lifespan] = None, websocket_any_origin: bool = False, form_limits: Optional[soyokaze.MultipartLimits] = None, json_max_depth: int = RequestContext.JSON_MAX_DEPTH, trusted_proxies: Optional[TrustedProxies] = None) -> None:
        Router.__init__(self, dependencies=dependencies)
        self.middlewares: List[Middleware] = []
        self.chain: Handler = self.dispatch
        self.exception_handlers: Dict[Type[BaseException], ExceptionHandler] = {
            HTTPException: Akikaze.http_exception,
            RequestValidationError: Akikaze.validation_exception,
        }
        self.lifespan: Optional[Lifespan] = lifespan
        self.websocket_any_origin: bool = websocket_any_origin
        self.form_limits: Optional[soyokaze.MultipartLimits] = form_limits
        self.json_max_depth: int = json_max_depth
        self.trusted_proxies: Optional[TrustedProxies] = trusted_proxies

    @staticmethod
    def wrap_middleware(middleware: Middleware, next_handler: Handler) -> Handler:
        """``next_handler`` with ``middleware`` run around it."""
        async def handler(request: Request) -> Response:
            return await middleware(request, next_handler)
        return handler

    def add_middleware(self, middleware: Middleware) -> Middleware:
        """Runs ``middleware`` around every request.

        A middleware is called with the request and ``call_next``, which
        answers it with everything inside; what it returns is the response.
        The middleware added last runs outermost. Exception handlers run
        inside every middleware, so a middleware sees their responses.
        """
        self.middlewares.append(middleware)
        self.chain = Akikaze.wrap_middleware(middleware, self.chain)
        return middleware

    def middleware(self, kind: str = "http") -> Callable[[Middleware], Middleware]:
        """A decorator form of :meth:`add_middleware`. ``kind`` is there so
        that FastAPI's ``@app.middleware("http")`` reads the same; ``"http"``
        is the only kind."""
        if kind != "http":
            raise ValueError(f"middleware is for 'http' only, not {kind!r}")
        return self.add_middleware

    def add_exception_handler(self, kind: Type[BaseException], handler: ExceptionHandler) -> ExceptionHandler:
        """Answers with ``handler`` when answering a request raises ``kind``.

        The handler registered for the nearest class in the exception's
        method resolution order is used. Without one, the exception reaches
        Soyokaze, which answers ``500`` and prints the traceback.
        """
        self.exception_handlers[kind] = handler
        return handler

    def exception_handler(self, kind: Type[BaseException]) -> Callable[[ExceptionHandler], ExceptionHandler]:
        """A decorator form of :meth:`add_exception_handler`."""
        def decorator(handler: ExceptionHandler) -> ExceptionHandler:
            return self.add_exception_handler(kind, handler)
        return decorator

    def find_exception_handler(self, kind: Type[BaseException]) -> Optional[ExceptionHandler]:
        for base in kind.__mro__:
            handler = self.exception_handlers.get(base)
            if handler is not None:
                return handler
        return None

    @staticmethod
    async def http_exception(request: Request, error: HTTPException) -> Response:
        """The default handler of :class:`HTTPException`."""
        if error.status_code in (204, 304):
            return Response(error.status_code, headers=error.headers)
        return JSONResponse({"detail": error.detail}, status_code=error.status_code, headers=error.headers)

    @staticmethod
    async def validation_exception(request: Request, error: RequestValidationError) -> Response:
        """The default handler of :class:`RequestValidationError`: ``422``."""
        return JSONResponse({"detail": [issue.to_dict() for issue in error.issues]}, status_code=422)

    async def dispatch(self, request: Request) -> Response:
        """Answers ``request`` with its route, and exceptions with their handlers."""
        try:
            path = request.path()
            if path == "*" and request.method == soyokaze.Method.OPTIONS:
                # RFC 9110 §9.3.7: OPTIONS * asks about the server, not a resource.
                return Response(204)
            segments = PathPattern.split(path)
            if segments is None:
                raise HTTPException(400, "the path is not valid")
            route, params, allowed = self.match(request.method.as_str(), segments)
            if route is None:
                if allowed:
                    raise HTTPException(405, headers={"allow": ", ".join(sorted(allowed))})
                raise HTTPException(404)
            request.path_params = params
            return await route.handle(request, self.form_limits, self.json_max_depth)
        except Exception as error:
            handler = self.find_exception_handler(type(error))
            if handler is None:
                raise
            return await handler(request, error)

    def extend(self, request: soyokaze.Request) -> Request:
        """``request`` as an Akikaze request, with this application's
        :attr:`trusted_proxies`."""
        extended = Request.of(request)
        extended.trusted_proxies = self.trusted_proxies
        return extended

    async def on_request(self, request: soyokaze.Request) -> Response:
        return await self.chain(self.extend(request))

    async def accept_websocket(self, request: soyokaze.Request) -> bool:
        segments = PathPattern.split(request.path())
        if segments is None:
            return False
        route, _ = self.match_websocket(segments)
        return route is not None

    async def on_websocket(self, websocket: WebSocketConnection, request: soyokaze.Request) -> None:
        extended = self.extend(request)
        segments = PathPattern.split(extended.path())
        route, params = self.match_websocket(segments) if segments is not None else (None, {})
        if route is None:
            await websocket.close(CloseCode.POLICY_VIOLATION, "")
            return
        extended.path_params = params
        try:
            await route.handle(websocket, extended)
        except RequestValidationError:
            await websocket.close(CloseCode.POLICY_VIOLATION, "invalid parameters")
        except HTTPException:
            # A dependency shared with HTTP routes refused the request; a
            # WebSocket has no status to answer with, so it is closed.
            await websocket.close(CloseCode.POLICY_VIOLATION, "")
        except WebSocketException as error:
            await websocket.close(CloseCode(error.code), error.reason)

    def lifespan_context(self) -> AsyncContextManager[None]:
        """The application's lifespan, or one that does nothing."""
        if self.lifespan is None:
            return contextlib.nullcontext()
        return self.lifespan(self)

    async def serve(self, binds: Sequence[Union[Bind, Port, str]], config: Optional[ServerConfig] = None, *, ready: Optional[Callable[[Serving], None]] = None, inherited: Sequence[Inherited] = ()) -> None:
        """Serves on every bind until the task running this is cancelled.

        ``binds`` are :class:`Bind` objects, their text (``"tcp://[::]:8000"``,
        ``"quic://0.0.0.0:8443"``, ``"unix:/run/app.sock"``) or
        :class:`soyokaze.Port` objects, which listen on ``config.address``;
        see :class:`Serving` for how they are served.

        The lifespan is entered first and left last. Cancelling is how
        serving is asked to stop, so the servers are closed and the lifespan
        left as on a normal exit, and the cancellation is raised after. When
        a bind fails, the lifespan is left the same way before
        :class:`BindError` is raised.
        ``ready`` is called with the :class:`Serving` once every bind
        listens, to learn the ports bound. ``inherited`` are sockets this
        process was handed open, served beside ``binds``, which may then be
        empty (see :meth:`Serving.start`).
        """
        stopped: Optional[BaseException] = None
        async with self.lifespan_context():
            try:
                serving = await Serving.start(self, binds, config, inherited=inherited)
            except Exception as error:
                # Binding failed: leave the lifespan as on a normal exit, so
                # what it started is stopped, then raise the failure.
                stopped = error
            else:
                async with serving:
                    if ready is not None:
                        ready(serving)
                    try:
                        await asyncio.Event().wait()
                    except asyncio.CancelledError as error:
                        stopped = error
        if stopped is not None:
            raise stopped

    async def serve_until_signalled(self, binds: Sequence[Union[Bind, Port, str]], config: Optional[ServerConfig] = None, *, ready: Optional[Callable[[Serving], None]] = None, inherited: Sequence[Inherited] = ()) -> None:
        """:meth:`serve` until the process receives ``SIGINT`` or ``SIGTERM``,
        then returns once the servers have closed and the lifespan is left.

        The handlers are installed even when ``SIGINT`` was inherited as
        ignored, as it is by a process a shell starts in the background, so
        both signals always stop the server the same way. A signal that
        arrives while stopping is ignored: a second cancellation would cut
        the close and the lifespan short. Cancelling the task running this
        also stops it, and the cancellation is raised then.
        """
        loop = asyncio.get_running_loop()
        task = asyncio.current_task()
        if task is None:
            raise RuntimeError("serve_until_signalled runs in a task")
        signalled = asyncio.Event()

        def stop() -> None:
            if signalled.is_set():
                return
            signalled.set()
            task.cancel()

        numbers = (signal.SIGINT, signal.SIGTERM)
        for number in numbers:
            loop.add_signal_handler(number, stop)
        try:
            await self.serve(binds, config, ready=ready, inherited=inherited)
        except asyncio.CancelledError:
            if not signalled.is_set():
                raise
            if sys.version_info >= (3, 11):
                # Python 3.10 does not count cancellations, so has none to undo.
                task.uncancel()
        finally:
            for number in numbers:
                loop.remove_signal_handler(number)

    def run(self, *binds: Union[Bind, Port, str], config: Optional[ServerConfig] = None) -> None:
        """Serves on ``binds`` until ``SIGINT`` (Ctrl+C) or ``SIGTERM``.

        With no binds, serves TCP port 8000 on ``config.address``
        (``127.0.0.1`` by default)::

            app.run()
            app.run("tcp://[::]:8000", "quic://[::]:8000", "unix:/run/app.sock", config=config)
        """
        asyncio.run(self.serve_until_signalled(list(binds) if binds else [Bind.TCP(8000)], config))
