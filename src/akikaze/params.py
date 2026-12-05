import inspect
from typing import Any, Callable, ClassVar, Optional

class Param:
    """Says where an endpoint's parameter is read from.

    Given as the parameter's default (``limit: int = Query(10)``) or in
    ``Annotated`` (``limit: Annotated[int, Query()] = 10``). ``default`` is
    used when the request carries no value; leaving it out makes the value
    required. ``alias`` is the name the value is read under, when it differs
    from the parameter's name.
    """

    source: ClassVar[str] = ""
    """Where the value is read from: ``path``, ``query``, ``header``,
    ``cookie``, ``body`` or ``form``."""

    MISSING: ClassVar[Any] = inspect.Parameter.empty
    """The default of a value that is required."""

    def __init__(self, default: Any = inspect.Parameter.empty, *, alias: Optional[str] = None) -> None:
        # Any: a default is whatever value the parameter takes.
        self.default: Any = default
        self.alias: Optional[str] = alias

    def required(self) -> bool:
        return self.default is Param.MISSING

    def __repr__(self) -> str:
        default = "" if self.required() else repr(self.default)
        return f"{type(self).__name__}({default})"

class Path(Param):
    """A parameter of the path template, like ``{item_id}``. Always required."""

    source: ClassVar[str] = "path"

class Query(Param):
    """A query parameter. A list type collects every value given under the name."""

    source: ClassVar[str] = "query"

class Header(Param):
    """A header field. With ``convert_underscores``, the parameter
    ``user_agent`` reads ``User-Agent``. A list type collects every field
    with the name."""

    source: ClassVar[str] = "header"

    def __init__(self, default: Any = inspect.Parameter.empty, *, alias: Optional[str] = None, convert_underscores: bool = True) -> None:
        super().__init__(default, alias=alias)
        self.convert_underscores: bool = convert_underscores

class Cookie(Param):
    """A cookie the request carries."""

    source: ClassVar[str] = "cookie"

class Body(Param):
    """The request body read as JSON.

    When an endpoint has one body parameter, the whole body is its value;
    with ``embed``, or when there are several, the body is an object and
    each takes the member under its name.
    """

    source: ClassVar[str] = "body"

    def __init__(self, default: Any = inspect.Parameter.empty, *, alias: Optional[str] = None, embed: bool = False) -> None:
        super().__init__(default, alias=alias)
        self.embed: bool = embed

class Form(Param):
    """A field of a URL-encoded or ``multipart/form-data`` body.

    Annotated as :class:`soyokaze.FormField`, the parameter receives the
    field itself (an uploaded file has ``filename`` and ``content_type``);
    otherwise it receives the field's text.
    """

    source: ClassVar[str] = "form"

class Depends:
    """Says a parameter is the result of calling ``dependency``.

    The dependency's own parameters are read the way an endpoint's are. Its
    result is computed once per request and shared, unless ``use_cache`` is
    ``False``. A dependency that ``yield``s gives the yielded value, and the
    code after its ``yield`` runs once the endpoint has returned or raised.
    Without ``dependency``, the parameter's annotation is called.
    """

    def __init__(self, dependency: Optional[Callable[..., Any]] = None, *, use_cache: bool = True) -> None:
        # Any: a dependency may take and return anything.
        self.dependency: Optional[Callable[..., Any]] = dependency
        self.use_cache: bool = use_cache

    def __repr__(self) -> str:
        name = getattr(self.dependency, "__qualname__", repr(self.dependency))
        return f"Depends({name})"
