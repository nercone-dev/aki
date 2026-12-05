import pytest
import soyokaze

from akikaze import Akikaze, PathPattern, Router
from helpers import Call

class TestPathPattern:
    def test_static_template_matches_only_itself(self) -> None:
        pattern = PathPattern("/users/me")
        assert pattern.is_static()
        assert pattern.match(("users", "me")) == {}
        assert pattern.match(("users", "you")) is None
        assert pattern.match(("users", "me", "")) is None

    def test_parameter_takes_one_segment(self) -> None:
        pattern = PathPattern("/items/{item_id}/parts/{part}")
        assert pattern.match(("items", "7", "parts", "a")) == {"item_id": "7", "part": "a"}
        assert pattern.match(("items", "7", "parts")) is None
        assert pattern.match(("items", "", "parts", "a")) is None

    def test_path_parameter_takes_the_rest(self) -> None:
        pattern = PathPattern("/files/{rest:path}")
        assert pattern.match(("files", "a", "b.txt")) == {"rest": "a/b.txt"}
        assert pattern.match(("files", "")) == {"rest": ""}
        assert pattern.match(("files",)) is None

    def test_split_decodes_each_segment(self) -> None:
        # RFC 3986 §2.2: an encoded "/" is data, not a separator.
        assert PathPattern.split("/a%2Fb/caf%C3%A9") == ("a/b", "café")
        assert PathPattern.split("/") == ("",)
        assert PathPattern.split("/a/") == ("a", "")

    def test_split_refuses_what_is_not_a_utf8_path(self) -> None:
        assert PathPattern.split("/caf%E9") is None
        assert PathPattern.split("*") is None
        assert PathPattern.split("") is None

    @pytest.mark.parametrize("template", ["items", "/{1x}", "/{a}/{a}", "/a{b}", "/{rest:path}/x", "/{x:int}"])
    def test_bad_templates_are_refused(self, template: str) -> None:
        with pytest.raises(ValueError):
            PathPattern(template)

class TestDispatch:
    def test_unknown_path_is_404(self) -> None:
        app = Akikaze()
        assert Call.json(app, "GET", "/nothing") == (404, {"detail": "Not Found"})

    def test_known_path_with_other_method_is_405_with_allow(self) -> None:
        # RFC 9110 §15.5.6: a 405 MUST carry Allow listing the methods the target supports.
        app = Akikaze()
        app.route("/thing", methods=["POST", "PUT"])(lambda: None)
        response, _ = Call.run(app, "DELETE", "/thing")
        assert response.status_code == 405
        assert response.headers.get("allow") == "POST, PUT"

    def test_allow_gathers_every_route_at_the_path(self) -> None:
        app = Akikaze()

        @app.get("/items/{item_id}")
        async def read(item_id: int) -> None:
            return None

        @app.delete("/items/{item_id}")
        async def remove(item_id: int) -> None:
            return None

        response, _ = Call.run(app, "PATCH", "/items/1")
        assert response.status_code == 405
        assert response.headers.get("allow") == "DELETE, GET, HEAD"

    def test_get_route_answers_head(self) -> None:
        # RFC 9110 §9.3.2: HEAD is GET without content.
        app = Akikaze()

        @app.get("/")
        async def root() -> dict:
            return {"a": 1}

        response, _ = Call.run(app, "HEAD", "/")
        assert response.status_code == 200

    @pytest.mark.parametrize("method", ["get", "Post", "BREW", ""])
    def test_route_with_a_name_that_is_not_a_method_is_refused(self, method: str) -> None:
        # RFC 9110 §9.1: the method token is case-sensitive, so "get" is not GET.
        with pytest.raises(ValueError):
            Akikaze().route("/", methods=[method])(lambda: None)

    def test_method_given_as_soyokaze_method(self) -> None:
        app = Akikaze()
        app.route("/", methods=[soyokaze.Method.PUT])(lambda: "put")
        assert Call.json(app, "PUT", "/") == (200, "put")

    def test_static_route_wins_over_earlier_parameter_route(self) -> None:
        app = Akikaze()

        @app.get("/users/{user_id}")
        async def user(user_id: str) -> dict:
            return {"user": user_id}

        @app.get("/users/me")
        async def me() -> dict:
            return {"user": "me"}

        assert Call.json(app, "GET", "/users/me") == (200, {"user": "me"})
        assert Call.json(app, "GET", "/users/42") == (200, {"user": "42"})

    def test_parameter_routes_are_tried_in_order(self) -> None:
        app = Akikaze()

        @app.get("/a/{x}")
        async def first(x: str) -> str:
            return "first"

        @app.get("/{y}/b")
        async def second(y: str) -> str:
            return "second"

        assert Call.json(app, "GET", "/a/b") == (200, "first")

    def test_encoded_slash_stays_in_the_parameter(self) -> None:
        app = Akikaze()

        @app.get("/files/{name}")
        async def file(name: str) -> str:
            return name

        assert Call.json(app, "GET", "/files/a%2Fb") == (200, "a/b")

    def test_template_text_matches_the_decoded_path(self) -> None:
        app = Akikaze()
        app.get("/café")(lambda: "café")
        assert Call.json(app, "GET", "/caf%C3%A9") == (200, "café")

    def test_path_that_does_not_decode_is_400(self) -> None:
        app = Akikaze()
        assert Call.json(app, "GET", "/caf%E9")[0] == 400

    def test_trailing_slash_is_a_different_path(self) -> None:
        app = Akikaze()
        app.get("/items")(lambda: [])
        assert Call.json(app, "GET", "/items")[0] == 200
        assert Call.json(app, "GET", "/items/")[0] == 404

class TestRouter:
    def test_include_router_adds_prefixes(self) -> None:
        inner = Router(prefix="/v1")

        @inner.get("/items/{item_id}")
        async def item(item_id: int) -> int:
            return item_id

        app = Akikaze()
        app.include_router(inner, prefix="/api")
        assert Call.json(app, "GET", "/api/v1/items/3") == (200, 3)
        assert Call.json(app, "GET", "/v1/items/3")[0] == 404

    def test_include_router_copies_routes(self) -> None:
        inner = Router()
        app = Akikaze()
        app.include_router(inner)
        inner.get("/late")(lambda: None)
        assert Call.json(app, "GET", "/late")[0] == 404

    @pytest.mark.parametrize("prefix", ["api", "/api/"])
    def test_bad_prefixes_are_refused(self, prefix: str) -> None:
        with pytest.raises(ValueError):
            Router(prefix=prefix)
        with pytest.raises(ValueError):
            Akikaze().include_router(Router(), prefix=prefix)

    def test_route_without_methods_is_refused(self) -> None:
        with pytest.raises(ValueError):
            Akikaze().route("/", methods=[])(lambda: None)
