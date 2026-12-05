import dataclasses
import enum
from typing import Annotated, Dict, List, Optional

import pytest

from akikaze import Akikaze, Body, Cookie, Form, FormField, Header, Path, Query, Request
from helpers import Call

@dataclasses.dataclass
class Item:
    name: str
    price: float
    tags: List[str] = dataclasses.field(default_factory=list)

class Color(enum.Enum):
    RED = "red"
    BLUE = "blue"

class TestPathParameters:
    def test_converted_to_the_annotation(self) -> None:
        app = Akikaze()

        @app.get("/items/{item_id}/{color}")
        async def item(item_id: int, color: Color) -> dict:
            return {"id": item_id, "color": color}

        assert Call.json(app, "GET", "/items/5/red") == (200, {"id": 5, "color": "red"})

    def test_invalid_value_is_422_located_in_the_path(self) -> None:
        app = Akikaze()

        @app.get("/items/{item_id}")
        async def item(item_id: int) -> int:
            return item_id

        status, body = Call.json(app, "GET", "/items/five")
        assert status == 422
        assert body["detail"][0]["loc"] == ["path", "item_id"]

    def test_parameter_the_template_lacks_is_refused_at_once(self) -> None:
        app = Akikaze()
        with pytest.raises(TypeError):
            app.get("/items")(lambda item_id=Path(): item_id)

class TestQueryParameters:
    def test_required_optional_and_defaulted(self) -> None:
        app = Akikaze()

        @app.get("/search")
        async def search(q: str, limit: int = 10, page: Optional[int] = None) -> dict:
            return {"q": q, "limit": limit, "page": page}

        assert Call.json(app, "GET", "/search?q=a") == (200, {"q": "a", "limit": 10, "page": None})
        assert Call.json(app, "GET", "/search?q=a+b&limit=3&page=2") == (200, {"q": "a b", "limit": 3, "page": 2})
        status, body = Call.json(app, "GET", "/search")
        assert status == 422
        assert body["detail"] == [{"loc": ["query", "q"], "msg": "Field required", "type": "missing"}]

    def test_every_issue_is_reported(self) -> None:
        app = Akikaze()

        @app.get("/search")
        async def search(a: int, b: float, c: bool) -> None:
            return None

        status, body = Call.json(app, "GET", "/search?a=x&b=y&c=maybe")
        assert status == 422
        assert [issue["loc"] for issue in body["detail"]] == [["query", "a"], ["query", "b"], ["query", "c"]]

    def test_list_collects_every_value(self) -> None:
        app = Akikaze()

        @app.get("/")
        async def root(tag: List[int] = Query([])) -> List[int]:
            return tag

        assert Call.json(app, "GET", "/?tag=1&tag=2&tag=3") == (200, [1, 2, 3])
        assert Call.json(app, "GET", "/") == (200, [])
        status, body = Call.json(app, "GET", "/?tag=1&tag=x")
        assert status == 422
        assert body["detail"][0]["loc"] == ["query", "tag", 1]

    def test_alias_and_annotated(self) -> None:
        app = Akikaze()

        @app.get("/")
        async def root(item_query: Annotated[str, Query(alias="item-query")], size: Annotated[int, Query()] = 1) -> list:
            return [item_query, size]

        assert Call.json(app, "GET", "/?item-query=x&size=4") == (200, ["x", 4])

    def test_default_inside_annotated_is_refused(self) -> None:
        app = Akikaze()

        def endpoint(q: Annotated[int, Query(3)]) -> int:
            return q

        with pytest.raises(TypeError):
            app.get("/y")(endpoint)

class TestHeadersAndCookies:
    def test_header_name_from_parameter(self) -> None:
        app = Akikaze()

        @app.get("/")
        async def root(user_agent: str = Header(), x_raw: Optional[str] = Header(None, convert_underscores=False)) -> list:
            return [user_agent, x_raw]

        assert Call.json(app, "GET", "/", headers={"User-Agent": "test", "x_raw": "r"}) == (200, ["test", "r"])
        status, body = Call.json(app, "GET", "/")
        assert status == 422
        assert body["detail"][0]["loc"] == ["header", "user-agent"]

    def test_repeated_header_as_list(self) -> None:
        app = Akikaze()

        @app.get("/")
        async def root(x_tag: List[str] = Header()) -> List[str]:
            return x_tag

        response, data = Call.run(app, "GET", "/", headers=[("x-tag", "a"), ("x-tag", "b")])  # type: ignore[arg-type]
        assert response.status_code == 200
        assert data == b'["a", "b"]'

    def test_cookie(self) -> None:
        app = Akikaze()

        @app.get("/")
        async def root(session: str = Cookie(), theme: str = Cookie("light")) -> list:
            return [session, theme]

        assert Call.json(app, "GET", "/", headers={"cookie": "session=abc; other=1"}) == (200, ["abc", "light"])

class TestBody:
    def test_dataclass_body(self) -> None:
        app = Akikaze()

        @app.post("/items", status_code=201)
        async def create(item: Item) -> Item:
            return item

        assert Call.json(app, "POST", "/items", body={"name": "a", "price": 2}) == (201, {"name": "a", "price": 2.0, "tags": []})

    def test_nested_issues_are_located(self) -> None:
        app = Akikaze()

        @app.post("/items")
        async def create(items: List[Item]) -> int:
            return len(items)

        status, body = Call.json(app, "POST", "/items", body=[{"name": "a", "price": 1}, {"name": "b", "price": "x", "tags": [1]}])
        assert status == 422
        assert [issue["loc"] for issue in body["detail"]] == [["body", 1, "price"], ["body", 1, "tags", 0]]

    def test_missing_body_is_422(self) -> None:
        app = Akikaze()

        @app.post("/items")
        async def create(item: Item) -> None:
            return None

        assert Call.json(app, "POST", "/items") == (422, {"detail": [{"loc": ["body"], "msg": "Field required", "type": "missing"}]})

    def test_optional_body(self) -> None:
        app = Akikaze()

        @app.post("/items")
        async def create(item: Optional[Item] = None) -> bool:
            return item is None

        assert Call.json(app, "POST", "/items") == (200, True)

    def test_body_that_is_not_json_is_422(self) -> None:
        app = Akikaze()

        @app.post("/items")
        async def create(item: Item) -> None:
            return None

        status, body = Call.json(app, "POST", "/items", body="{oops")
        assert status == 422
        assert body["detail"][0]["type"] == "json_invalid"

    def test_other_media_type_is_415(self) -> None:
        # RFC 9110 §15.5.16: content in a format the target does not support.
        app = Akikaze()

        @app.post("/items")
        async def create(item: Item) -> None:
            return None

        assert Call.json(app, "POST", "/items", headers={"content-type": "text/plain"}, body="{}")[0] == 415

    def test_json_suffix_media_type_is_json(self) -> None:
        # RFC 6839 §3.1: +json names a JSON-based format.
        app = Akikaze()

        @app.post("/")
        async def create(data: Dict[str, int]) -> Dict[str, int]:
            return data

        assert Call.json(app, "POST", "/", headers={"content-type": "application/merge-patch+json"}, body={"a": 1}) == (200, {"a": 1})

    def test_several_body_parameters_are_embedded(self) -> None:
        app = Akikaze()

        @app.post("/")
        async def create(item: Item, count: int = Body()) -> list:
            return [item.name, count]

        assert Call.json(app, "POST", "/", body={"item": {"name": "a", "price": 1}, "count": 2}) == (200, ["a", 2])
        status, body = Call.json(app, "POST", "/", body={"item": {"name": "a", "price": 1}})
        assert status == 422
        assert body["detail"][0]["loc"] == ["body", "count"]

    def test_embed_one_parameter(self) -> None:
        app = Akikaze()

        @app.post("/")
        async def create(item: Item = Body(embed=True)) -> str:
            return item.name

        assert Call.json(app, "POST", "/", body={"item": {"name": "a", "price": 1}}) == (200, "a")
        assert Call.json(app, "POST", "/", body=[1])[0] == 422

class TestForm:
    def test_urlencoded_form(self) -> None:
        app = Akikaze()

        @app.post("/login")
        async def login(username: str = Form(), remember: bool = Form(False)) -> list:
            return [username, remember]

        headers = {"content-type": "application/x-www-form-urlencoded"}
        assert Call.json(app, "POST", "/login", headers=headers, body="username=a%20b&remember=on") == (200, ["a b", True])
        assert Call.json(app, "POST", "/login", headers=headers, body="remember=on")[0] == 422

    def test_multipart_file(self) -> None:
        app = Akikaze()

        @app.post("/upload")
        async def upload(file: FormField = Form()) -> list:
            return [file.filename, file.value.decode()]

        boundary = "XyZ"
        body = (f"--{boundary}\r\nContent-Disposition: form-data; name=\"file\"; filename=\"a.txt\"\r\nContent-Type: text/plain\r\n\r\nhello\r\n--{boundary}--\r\n")
        assert Call.json(app, "POST", "/upload", headers={"content-type": f"multipart/form-data; boundary={boundary}"}, body=body) == (200, ["a.txt", "hello"])

    def test_form_of_another_media_type_is_415(self) -> None:
        app = Akikaze()

        @app.post("/login")
        async def login(username: str = Form()) -> str:
            return username

        assert Call.json(app, "POST", "/login", headers={"content-type": "application/json"}, body="{}")[0] == 415

    def test_form_and_json_body_together_are_refused(self) -> None:
        app = Akikaze()

        def endpoint(item: Item, name: str = Form()) -> None:
            return None

        with pytest.raises(TypeError):
            app.post("/")(endpoint)

class TestRequestInjection:
    def test_request_is_passed(self) -> None:
        app = Akikaze()

        @app.get("/items/{item_id}")
        async def item(request: Request, item_id: str) -> list:
            return [request.path(), request.path_params]

        assert Call.json(app, "GET", "/items/x?y=1") == (200, ["/items/x", {"item_id": "x"}])

    def test_unsupported_parameter_kinds_are_refused(self) -> None:
        app = Akikaze()

        def variadic(*args: int) -> None:
            return None

        with pytest.raises(TypeError):
            app.get("/")(variadic)
