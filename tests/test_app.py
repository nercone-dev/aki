import asyncio
import contextlib
import os
import signal
import threading
from typing import AsyncIterator, Iterator, List

import pytest
import soyokaze

from akikaze import Akikaze, BindError, Depends, Handler, HTMLResponse, HTTPException, PlainTextResponse, Request, Response, Router, WebSocketConnection, WebSocketException
from helpers import Call

class TestDependencies:
    def test_result_is_passed_and_shared_within_a_request(self) -> None:
        app = Akikaze()
        calls: List[str] = []

        async def token(x_token: str = "none") -> str:
            calls.append(x_token)
            return x_token

        async def user(value: str = Depends(token)) -> str:
            return f"user:{value}"

        @app.get("/")
        async def root(a: str = Depends(token), b: str = Depends(user)) -> list:
            return [a, b]

        assert Call.json(app, "GET", "/?x_token=t") == (200, ["t", "user:t"])
        assert calls == ["t"]

    def test_use_cache_false_calls_again(self) -> None:
        app = Akikaze()
        calls: List[int] = []

        def counter() -> int:
            calls.append(1)
            return len(calls)

        @app.get("/")
        async def root(a: int = Depends(counter), b: int = Depends(counter, use_cache=False)) -> list:
            return [a, b]

        assert Call.json(app, "GET", "/") == (200, [1, 2])

    def test_yield_cleanup_runs_after_the_endpoint(self) -> None:
        app = Akikaze()
        events: List[str] = []

        async def resource() -> AsyncIterator[str]:
            events.append("open")
            try:
                yield "r"
            finally:
                events.append("close")

        def sync_resource() -> Iterator[str]:
            events.append("sync open")
            yield "s"
            events.append("sync close")

        @app.get("/")
        async def root(r: str = Depends(resource), s: str = Depends(sync_resource)) -> list:
            events.append("endpoint")
            return [r, s]

        assert Call.json(app, "GET", "/") == (200, ["r", "s"])
        assert events == ["open", "sync open", "endpoint", "sync close", "close"]

    def test_yield_dependency_sees_the_endpoint_exception(self) -> None:
        app = Akikaze()
        seen: List[BaseException] = []

        async def resource() -> AsyncIterator[None]:
            try:
                yield None
            except HTTPException as error:
                seen.append(error)
                raise

        @app.get("/")
        async def root(r: None = Depends(resource)) -> None:
            raise HTTPException(409, "conflict")

        assert Call.json(app, "GET", "/") == (409, {"detail": "conflict"})
        assert len(seen) == 1

    def test_sync_callables_run_off_the_event_loop(self) -> None:
        app = Akikaze()
        threads: List[bool] = []

        def dependency() -> None:
            threads.append(threading.current_thread() is threading.main_thread())

        @app.get("/")
        def root(d: None = Depends(dependency)) -> None:
            threads.append(threading.current_thread() is threading.main_thread())

        Call.json(app, "GET", "/")
        assert threads == [False, False]

    def test_class_dependency_from_the_annotation(self) -> None:
        app = Akikaze()

        class Paging:
            def __init__(self, skip: int = 0, limit: int = 10) -> None:
                self.skip = skip
                self.limit = limit

        @app.get("/")
        async def root(paging: Paging = Depends()) -> list:
            return [paging.skip, paging.limit]

        assert Call.json(app, "GET", "/?skip=5") == (200, [5, 10])

    def test_issues_of_dependencies_and_endpoint_are_gathered(self) -> None:
        app = Akikaze()

        async def needs(a: int) -> int:
            return a

        @app.get("/")
        async def root(x: int = Depends(needs), b: int = 0) -> None:
            return None

        status, body = Call.json(app, "GET", "/?b=no")
        assert status == 422
        assert [issue["loc"] for issue in body["detail"]] == [["query", "a"], ["query", "b"]]

    def test_route_router_and_app_dependencies_run_in_order(self) -> None:
        events: List[str] = []

        def mark(name: str) -> Depends:
            def dependency() -> None:
                events.append(name)
            return Depends(dependency)

        app = Akikaze(dependencies=[mark("app")])
        router = Router(dependencies=[mark("router")])

        @router.get("/", dependencies=[mark("route")])
        async def root() -> None:
            events.append("endpoint")

        app.include_router(router, dependencies=[mark("include")])
        Call.json(app, "GET", "/")
        assert events == ["app", "include", "router", "route", "endpoint"]

    def test_guard_can_refuse(self) -> None:
        async def admin(x_role: str = "") -> None:
            if x_role != "admin":
                raise HTTPException(403, headers={"www-authenticate": "Bearer"})

        app = Akikaze(dependencies=[Depends(admin)])
        app.get("/")(lambda: "ok")
        response, data = Call.run(app, "GET", "/")
        assert response.status_code == 403
        assert response.headers.get("www-authenticate") == "Bearer"
        assert Call.json(app, "GET", "/?x_role=admin") == (200, "ok")

class TestResponses:
    def test_response_is_sent_as_it_is(self) -> None:
        app = Akikaze()
        app.get("/")(lambda: PlainTextResponse("plain", status_code=202))
        response, data = Call.run(app, "GET", "/")
        assert (response.status_code, data) == (202, b"plain")

    def test_response_class(self) -> None:
        app = Akikaze()

        @app.get("/", response_class=HTMLResponse, status_code=201)
        async def root() -> str:
            return "<p>hi</p>"

        response, data = Call.run(app, "GET", "/")
        assert response.status_code == 201
        assert (response.headers.get("content-type") or "").startswith("text/html")
        assert data == b"<p>hi</p>"

    @pytest.mark.parametrize("status_code", [204, 304])
    def test_status_without_content_sends_none(self, status_code: int) -> None:
        # RFC 9110 §15.3.5 and §15.4.5: 204 and 304 have no content.
        app = Akikaze()
        app.delete("/", status_code=status_code)(lambda: {"ignored": True})
        response, data = Call.run(app, "DELETE", "/")
        assert (response.status_code, data) == (status_code, b"")

    def test_unencodable_value_is_500(self) -> None:
        app = Akikaze()
        app.get("/")(lambda: object())
        with pytest.raises(TypeError):
            Call.run(app, "GET", "/")

class TestMiddleware:
    def test_last_added_runs_outermost(self) -> None:
        app = Akikaze()
        order: List[str] = []
        app.get("/")(lambda: "ok")

        def named(name: str):
            async def middleware(request: Request, call_next: Handler) -> Response:
                order.append(f"{name} in")
                response = await call_next(request)
                order.append(f"{name} out")
                return response
            return middleware

        app.add_middleware(named("first"))
        app.middleware()(named("second"))
        Call.run(app, "GET", "/")
        assert order == ["second in", "first in", "first out", "second out"]

    def test_middleware_sees_handled_errors_and_scope(self) -> None:
        app = Akikaze()

        @app.middleware()
        async def stamp(request: Request, call_next: Handler) -> Response:
            request.scope["seen"] = True
            response = await call_next(request)
            response.headers.append("x-status", str(response.status_code))
            return response

        @app.get("/")
        async def root(request: Request) -> bool:
            return request.scope["seen"]

        response, data = Call.run(app, "GET", "/missing")
        assert response.headers.get("x-status") == "404"
        assert Call.json(app, "GET", "/") == (200, True)

class TestExceptionHandlers:
    def test_nearest_class_handles(self) -> None:
        class Base(Exception):
            pass

        class Child(Base):
            pass

        app = Akikaze()

        @app.exception_handler(Base)
        async def base(request: Request, error: Base) -> Response:
            return PlainTextResponse(type(error).__name__, status_code=418)

        def raise_child() -> None:
            raise Child()

        app.get("/")(raise_child)
        response, data = Call.run(app, "GET", "/")
        assert (response.status_code, data) == (418, b"Child")

    def test_custom_404(self) -> None:
        app = Akikaze()

        @app.exception_handler(HTTPException)
        async def handler(request: Request, error: HTTPException) -> Response:
            return PlainTextResponse(f"{error.status_code} at {request.path()}", status_code=error.status_code)

        response, data = Call.run(app, "GET", "/nowhere")
        assert (response.status_code, data) == (404, b"404 at /nowhere")

    def test_unhandled_exception_reaches_soyokaze(self) -> None:
        app = Akikaze()

        def fail() -> None:
            raise RuntimeError("boom")

        app.get("/")(fail)
        with pytest.raises(RuntimeError):
            Call.run(app, "GET", "/")

class TestServing:
    def test_over_a_real_server(self) -> None:
        events: List[str] = []

        @contextlib.asynccontextmanager
        async def lifespan(app: Akikaze) -> AsyncIterator[None]:
            events.append("start")
            yield
            events.append("stop")

        app = Akikaze(lifespan=lifespan)

        @app.get("/items/{item_id}")
        async def item(item_id: int) -> dict:
            return {"item_id": item_id}

        @app.websocket("/echo/{prefix}")
        async def echo(socket: WebSocketConnection, prefix: str) -> None:
            while (message := await socket.read()) is not None:
                await socket.write(f"{prefix}{message}")

        @app.websocket("/refuse")
        async def refuse(socket: WebSocketConnection) -> None:
            raise WebSocketException(soyokaze.CloseCode.POLICY_VIOLATION, "no")

        async def scenario() -> List[object]:
            ready: asyncio.Future = asyncio.get_running_loop().create_future()
            server = asyncio.create_task(app.serve([soyokaze.Port.TCP(0)], ready=lambda handle: ready.set_result(handle.port)))
            port = await ready
            client = soyokaze.Client()
            results: List[object] = []
            response = await client.get(f"http://127.0.0.1:{port}/items/9")
            results.append((response.status_code, await response.json()))
            response = await client.send(soyokaze.Request("HEAD", f"http://127.0.0.1:{port}/items/9"))
            results.append((response.status_code, await response.bytes()))
            async with await client.websocket(f"ws://127.0.0.1:{port}/echo/>") as socket:
                await socket.write("hi")
                results.append(await socket.read())
            response = await client.get(f"http://127.0.0.1:{port}/echo/x")
            results.append(response.status_code)
            server.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await server
            return results

        results = asyncio.run(scenario())
        assert results == [(200, {"item_id": 9}), (200, b""), ">hi", 404]
        assert events == ["start", "stop"]

    @pytest.mark.parametrize("number", [signal.SIGINT, signal.SIGTERM])
    def test_signal_stops_serving_and_finishes_the_lifespan(self, number: int) -> None:
        events: List[str] = []

        @contextlib.asynccontextmanager
        async def lifespan(app: Akikaze) -> AsyncIterator[None]:
            events.append("start")
            yield
            events.append("stop")

        app = Akikaze(lifespan=lifespan)

        async def scenario() -> None:
            ready: asyncio.Future = asyncio.get_running_loop().create_future()
            server = asyncio.create_task(app.serve_until_signalled([soyokaze.Port.TCP(0)], ready=lambda handle: ready.set_result(handle.port)))
            await ready
            os.kill(os.getpid(), number)
            await asyncio.wait_for(server, 10)

        asyncio.run(scenario())
        assert events == ["start", "stop"]

    def test_bind_failure_still_finishes_the_lifespan(self) -> None:
        events: List[str] = []

        @contextlib.asynccontextmanager
        async def lifespan(app: Akikaze) -> AsyncIterator[None]:
            events.append("start")
            yield
            events.append("stop")

        async def scenario() -> None:
            async with await soyokaze.Server().serve(Akikaze(), [soyokaze.Port.TCP(0)]) as taken:
                with pytest.raises(BindError):
                    await Akikaze(lifespan=lifespan).serve([soyokaze.Port.TCP(taken.port)], soyokaze.ServerConfig(reuseport=False))

        asyncio.run(scenario())
        assert events == ["start", "stop"]
