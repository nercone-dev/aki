"""Cases found in review: each reproduces a request that used to be answered wrongly."""

import dataclasses
import gzip
import json
from typing import Any, AsyncIterator, Dict, Iterator, NewType, Optional, Tuple, Union

import pytest
import soyokaze

from akikaze import Akikaze, Converter, Depends, Encoder, Form, HTTPException, PathPattern, Query, Response, ValidationError, WebSocketException
from helpers import Call

@dataclasses.dataclass
class Item:
    name: str

@dataclasses.dataclass
class Other:
    count: int

class TestDependencyExits:
    def test_yield_dependency_that_swallows_does_not_lose_the_response(self) -> None:
        app = Akikaze()

        async def quiet() -> AsyncIterator[int]:
            try:
                yield 1
            except Exception:
                pass

        def quiet_sync() -> Iterator[int]:
            try:
                yield 1
            except Exception:
                pass

        @app.get("/")
        async def root(a: int = Depends(quiet), b: int = Depends(quiet_sync)) -> None:
            raise HTTPException(418)

        assert Call.json(app, "GET", "/") == (418, {"detail": "I'm a teapot"})

class TestStatusCodes:
    @pytest.mark.parametrize("status_code", [100, 103, 199, 600])
    def test_interim_or_unknown_status_is_refused(self, status_code: int) -> None:
        # RFC 9110 §15.2: a 1xx response is interim and never ends a request.
        with pytest.raises(ValueError):
            HTTPException(status_code)
        with pytest.raises(ValueError):
            Akikaze().get("/", status_code=status_code)(lambda: None)

    def test_websocket_close_code_soyokaze_cannot_send_is_refused(self) -> None:
        with pytest.raises(ValueError):
            WebSocketException(4001)

class TestHostileInput:
    def test_integer_past_the_digit_limit_is_422(self) -> None:
        app = Akikaze()
        app.get("/")(lambda n: n)

        def number(n: int) -> int:
            return n

        app.get("/n")(number)
        assert Call.json(app, "GET", "/n?n=" + "1" * 5000)[0] == 422

    def test_json_number_past_the_digit_limit_is_422(self) -> None:
        app = Akikaze()

        @app.post("/")
        async def root(data: Dict[str, Any]) -> None:
            return None

        assert Call.json(app, "POST", "/", body='{"a": ' + "1" * 5000 + "}")[0] == 422

    def test_deep_json_is_422(self) -> None:
        app = Akikaze()

        @app.post("/")
        async def root(data: Dict[str, Any]) -> None:
            return None

        assert Call.json(app, "POST", "/", body='{"a": ' + "[" * 100000 + "]" * 100000 + "}")[0] == 422

    def test_huge_integer_for_float_is_422(self) -> None:
        with pytest.raises(ValidationError):
            Converter.convert(10 ** 400, float)

    def test_nan_in_json_is_422(self) -> None:
        # RFC 8259 §6: NaN and Infinity are not permitted.
        app = Akikaze()

        @app.post("/")
        async def root(data: Dict[str, Any]) -> None:
            return None

        assert Call.json(app, "POST", "/", body='{"a": NaN}')[0] == 422

    @pytest.mark.parametrize("target", ["/files/..", "/files/./a", "/files/..%2Fetc", "/files/a%2F..%2F..%2Fetc", "/files/%2E%2E"])
    def test_dot_segments_are_400(self, target: str) -> None:
        app = Akikaze()

        @app.get("/files/{rest:path}")
        async def files(rest: str) -> str:
            return rest

        assert Call.json(app, "GET", target)[0] == 400

    def test_dots_inside_a_name_are_kept(self) -> None:
        assert PathPattern.split("/a/..b/c.") == ("a", "..b", "c.")

class TestContentCoding:
    @pytest.mark.parametrize("media", ["application/json", "application/x-www-form-urlencoded"])
    def test_coded_body_is_415(self, media: str) -> None:
        # RFC 9110 §15.5.16: a content coding the server does not take is 415.
        app = Akikaze()

        @app.post("/json")
        async def json_body(item: Item) -> None:
            return None

        @app.post("/form")
        async def form(a: Optional[str] = Form(None)) -> None:
            return None

        target = "/json" if media == "application/json" else "/form"
        response, _ = Call.run(app, "POST", target, headers={"content-type": media, "content-encoding": "gzip"}, body=gzip.compress(b'{"name":"a"}'))
        assert response.status_code == 415
        assert response.headers.get("accept-encoding") == "identity"

class TestParameters:
    def test_union_of_dataclasses_is_the_body(self) -> None:
        app = Akikaze()

        @app.post("/")
        async def root(value: Union[Item, Other]) -> str:
            return type(value).__name__

        assert Call.json(app, "POST", "/", body={"count": 2}) == (200, "Other")

    def test_optional_form_without_a_body(self) -> None:
        app = Akikaze()

        @app.post("/")
        async def root(a: Optional[str] = Form(None)) -> Optional[str]:
            return a

        assert Call.json(app, "POST", "/") == (200, None)

    def test_form_issues_are_located_in_the_body(self) -> None:
        app = Akikaze()

        @app.post("/")
        async def root(a: int = Form()) -> int:
            return a

        status, body = Call.json(app, "POST", "/", headers={"content-type": "application/x-www-form-urlencoded"}, body="a=x")
        assert status == 422
        assert body["detail"][0]["loc"] == ["body", "a"]

    def test_new_type(self) -> None:
        UserId = NewType("UserId", int)
        app = Akikaze()

        def root(user: UserId) -> int:
            return user

        app.get("/")(root)
        assert Call.json(app, "GET", "/?user=5") == (200, 5)

    def test_unsupported_annotation_is_refused_at_once(self) -> None:
        def root(value: "list[Undefined]") -> None:  # type: ignore[name-defined]  # noqa: F821
            return None

        with pytest.raises((TypeError, NameError)):
            Akikaze().get("/")(root)

    def test_empty_tuple(self) -> None:
        assert Converter.convert([], Tuple[()]) == ()
        with pytest.raises(ValidationError):
            Converter.convert(["a"], Tuple[()])

class TestRouting:
    def test_explicit_head_route_wins_over_get(self) -> None:
        app = Akikaze()
        app.get("/h")(lambda: "get")

        @app.head("/h")
        async def head() -> Response:
            return Response(200, headers={"x-head": "1"})

        response, _ = Call.run(app, "HEAD", "/h")
        assert response.headers.get("x-head") == "1"

    def test_template_text_is_decoded(self) -> None:
        app = Akikaze()
        app.get("/caf%C3%A9")(lambda: "ok")
        assert Call.json(app, "GET", "/caf%C3%A9") == (200, "ok")

    def test_options_asterisk(self) -> None:
        # RFC 9110 §9.3.7: OPTIONS * asks about the server itself.
        response, _ = Call.run(Akikaze(), "OPTIONS", "*")
        assert response.status_code == 204

    def test_fastapi_style_middleware_decorator(self) -> None:
        app = Akikaze()
        app.middleware("http")(lambda request, call_next: call_next(request))
        with pytest.raises(ValueError):
            app.middleware("websocket")

class TestEncoderLimits:
    def test_non_utf8_bytes_are_a_type_error(self) -> None:
        with pytest.raises(TypeError):
            Encoder.encodable(b"\xff")
