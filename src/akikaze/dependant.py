import asyncio
import contextlib
import dataclasses
import functools
import inspect
import itertools
import json
import re
import types
import typing
from types import TracebackType
from typing import Any, Callable, ClassVar, Dict, FrozenSet, Iterator, List, Optional, Tuple, Type

import soyokaze
from soyokaze import FormField, WebSocketConnection

from .convert import Converter
from .exceptions import HTTPException, Issue, Location, RequestValidationError, ValidationError
from .params import Body, Depends, Header, Param
from .types import Request

class RequestContext:
    """What resolving one request's parameters keeps while it runs.

    Reads the query, the cookies and the body at most once however many
    parameters ask for them, remembers each cached dependency's result, and
    holds the exit stack the code after a dependency's ``yield`` runs from.
    ``embed`` says whether the JSON body is an object holding each body
    parameter under its name rather than the one body parameter itself.
    """

    MISSING: ClassVar[Any] = Param.MISSING
    """What a value the request does not carry is read as."""

    JSON_MAX_DEPTH: ClassVar[int] = 512
    """How deeply a JSON body may nest arrays and objects by default."""

    # A string left open runs to the end of the text, so that every match
    # succeeds: a pattern that needs the closing quote would rescan the rest
    # from every quote of an unterminated string, in quadratic time.
    JSON_STRING: ClassVar["re.Pattern[str]"] = re.compile(r'"[^"\\]*(?:\\.?[^"\\]*)*(?:"|\Z)', re.DOTALL)
    JSON_NOT_BRACKET: ClassVar["re.Pattern[str]"] = re.compile(r"[^\[\]{}]+")
    JSON_STEP: ClassVar[Dict[str, int]] = {"[": 1, "{": 1, "]": -1, "}": -1}

    def __init__(self, request: Request, stack: contextlib.AsyncExitStack, *, websocket: Optional[WebSocketConnection] = None, embed: bool = False, form_limits: Optional[soyokaze.MultipartLimits] = None, json_max_depth: int = JSON_MAX_DEPTH) -> None:
        self.request: Request = request
        self.stack: contextlib.AsyncExitStack = stack
        self.websocket: Optional[WebSocketConnection] = websocket
        self.embed: bool = embed
        self.form_limits: Optional[soyokaze.MultipartLimits] = form_limits
        self.json_max_depth: int = json_max_depth
        self.cache: Dict[Callable[..., Any], Any] = {}
        # Any: a dependency's result is whatever it returns.
        self.query: Optional[Dict[str, List[str]]] = None
        self.cookies: Optional[soyokaze.Cookie] = None
        self.body: Any = RequestContext.MISSING
        # Any: the body is whatever JSON value the request carries.
        self.body_read: bool = False
        self.form: Optional[soyokaze.Form] = None

    def query_values(self, name: str) -> List[str]:
        """Every value of the query parameter ``name``, in order."""
        if self.query is None:
            query: Dict[str, List[str]] = {}
            for key, value in self.request.params():
                query.setdefault(key, []).append(value)
            self.query = query
        return self.query.get(name, [])

    def cookie(self, name: str) -> Optional[str]:
        """The value of the cookie ``name``."""
        if self.cookies is None:
            self.cookies = self.request.cookies()
        return self.cookies.get(name)

    def media_type(self) -> str:
        """The request's media type, lowercased, without parameters."""
        return (self.request.headers.get("content-type") or "").split(";", 1)[0].strip().lower()

    async def json_body(self) -> Any:
        """The body read as JSON, or :attr:`MISSING` when it is empty.

        Raises :class:`HTTPException` ``415`` when ``Content-Type`` names
        something other than JSON, and :class:`RequestValidationError` when
        the body is not JSON.
        """
        # Any: see body.
        if self.body_read:
            return self.body
        self.check_coding()
        data = await self.request.bytes()
        self.body_read = True
        if not data:
            return self.body
        media = self.media_type()
        if media and media != "application/json" and not media.endswith("+json"):
            raise HTTPException(415, f"the body is {media}, not application/json")
        try:
            # RFC 8259 §8.1: UTF-8; a byte order mark may be ignored.
            text = data.decode("utf-8-sig")
        except UnicodeDecodeError:
            raise RequestValidationError([Issue(("body",), "JSON decode error: the body is not UTF-8", "json_invalid")]) from None
        # Fewer opening brackets than the limit cannot nest past it; counting
        # them is far cheaper than measuring the depth.
        if text.count("[") + text.count("{") > self.json_max_depth and RequestContext.json_depth(text) > self.json_max_depth:
            raise RequestValidationError([Issue(("body",), f"JSON decode error: arrays and objects nest deeper than {self.json_max_depth}", "json_invalid")])
        try:
            self.body = json.loads(text, parse_constant=RequestContext.refuse_constant)
        except json.JSONDecodeError as error:
            raise RequestValidationError([Issue(("body", error.pos), f"JSON decode error: {error.msg}", "json_invalid")]) from None
        except (ValueError, RecursionError) as error:
            # A number past Python's digit limit, a NaN or Infinity, or
            # nesting deeper than the parser can follow under a raised
            # json_max_depth.
            raise RequestValidationError([Issue(("body",), f"JSON decode error: {error}", "json_invalid")]) from None
        return self.body

    @classmethod
    def json_depth(cls, text: str) -> int:
        """How deeply the arrays and objects of the JSON text ``text`` nest:
        ``0`` for a scalar, ``1`` for ``[]`` or ``{}``. Brackets inside
        strings do not count. It does not check that ``text`` is JSON, and
        unlike the parser it uses no recursion, so any depth is measured."""
        brackets = cls.JSON_NOT_BRACKET.sub("", cls.JSON_STRING.sub("", text))
        return max(itertools.accumulate(map(cls.JSON_STEP.__getitem__, brackets)), default=0)

    @classmethod
    def refuse_constant(cls, name: str) -> Any:
        # RFC 8259 §6: NaN and Infinity are not JSON numbers.
        raise ValueError(f"{name} is not a JSON value")

    def check_coding(self) -> None:
        """Raises :class:`HTTPException` ``415`` when the body has a content
        coding (RFC 9110 §8.4): it is not decoded here, and reading coded
        octets as JSON or a form would misread them (RFC 9110 §15.5.16)."""
        codings = [coding.strip().lower() for value in self.request.headers.get_all("content-encoding") for coding in value.split(",")]
        if any(coding and coding != "identity" for coding in codings):
            raise HTTPException(415, "the body has a content coding", headers={"accept-encoding": "identity"})

    async def form_data(self) -> soyokaze.Form:
        """The body read as a URL-encoded or ``multipart/form-data`` form.

        Raises :class:`HTTPException`: ``415`` for another media type,
        ``413`` past the form limits, ``400`` for a form that does not parse.
        """
        if self.form is not None:
            return self.form
        self.check_coding()
        media = self.media_type()
        if not media and not await self.request.bytes():
            # No body at all: a form with no fields, so optional fields take
            # their defaults and required ones are reported missing.
            self.form = soyokaze.Form()
            return self.form
        if media != soyokaze.Form.URLENCODED and media != "multipart/form-data":
            raise HTTPException(415, f"the body is {media or 'untyped'}, not a form")
        try:
            self.form = await self.request.form(self.form_limits)
        except soyokaze.LimitError:
            raise HTTPException(413) from None
        except soyokaze.ProtocolError:
            raise HTTPException(400, "the form does not parse") from None
        return self.form

class Field:
    """One parameter of an endpoint or dependency read from the request.

    ``name`` is the parameter's name; ``key`` the name the value is read
    under; ``source`` where (see :attr:`Param.source`). ``multiple`` is set
    for a list type, which collects every value given under the key.
    """

    def __init__(self, name: str, key: str, source: str, annotation: Any, default: Any, embed: bool = False) -> None:
        # Any: an annotation is any type; a default any value.
        self.name: str = name
        self.key: str = key
        self.source: str = source
        self.annotation: Any = annotation
        self.default: Any = default
        self.embed: bool = embed
        Converter.check(annotation)
        self.multiple: bool = source in ("query", "header", "form") and Dependant.is_sequence(annotation)
        self.upload: bool = source == "form" and Dependant.mentions(annotation, FormField)

    def required(self) -> bool:
        return self.default is Param.MISSING

    def location(self, embed: bool) -> Location:
        if self.source == "body" and not embed:
            return ("body",)
        if self.source == "form":
            return ("body", self.key)
        return (self.source, self.key)

    async def raw(self, context: RequestContext) -> Any:
        """The value as the request carries it, or :attr:`RequestContext.MISSING`."""
        # Any: text, a list of it, a form field, or a JSON value.
        missing = RequestContext.MISSING
        request = context.request
        if self.source == "path":
            return request.path_params.get(self.key, missing)
        if self.source == "query":
            values = context.query_values(self.key)
            if self.multiple:
                return values if values else missing
            return values[0] if values else missing
        if self.source == "header":
            if self.multiple:
                listed = request.headers.get_all(self.key)
                return listed if listed else missing
            value = request.headers.get(self.key)
            return value if value is not None else missing
        if self.source == "cookie":
            value = context.cookie(self.key)
            return value if value is not None else missing
        if self.source == "body":
            body = await context.json_body()
            if not context.embed or body is missing:
                return body
            if not isinstance(body, dict):
                raise RequestValidationError([Issue(("body",), "Input should be a valid dictionary", "dict_type")])
            return body.get(self.key, missing)
        if self.source == "form":
            form = await context.form_data()
            fields = form.get_all(self.key)
            if not fields:
                return missing
            if self.upload:
                return fields if self.multiple else fields[0]
            texts = [field.text() for field in fields]
            if any(text is None for text in texts):
                raise RequestValidationError([Issue(self.location(context.embed), "Value should be UTF-8 text", "string_unicode")])
            return texts if self.multiple else texts[0]
        raise ValueError(f"unknown source {self.source!r}")

    async def read(self, context: RequestContext) -> Any:
        """The converted value, or the default when the request has none.

        Raises :class:`RequestValidationError` with the issues found.
        """
        # Any: the value has the field's annotated type.
        raw = await self.raw(context)
        if raw is RequestContext.MISSING:
            if self.required():
                raise RequestValidationError([Issue(self.location(context.embed), "Field required", "missing")])
            return self.default
        try:
            return Converter.convert(raw, self.annotation)
        except ValidationError as error:
            location = self.location(context.embed)
            raise RequestValidationError([issue.prefixed(*location) for issue in error.issues]) from None

    def __repr__(self) -> str:
        return f"Field({self.name!r}, {self.source}:{self.key!r})"

class Dependant:
    """A callable with what each of its parameters is read from.

    A parameter is, in this order: a dependency, when marked with
    :class:`Depends`; the request, when annotated as one; the WebSocket,
    when annotated as :class:`soyokaze.WebSocketConnection`; read from where
    its :class:`Param` says; a path parameter, when the path template names
    it; the JSON body, when its type is a dataclass, a mapping, or a list of
    them; a query parameter otherwise.

    Everything is worked out when the dependant is made, so a mistake in a
    signature raises :class:`TypeError` at once rather than on the first
    request.
    """

    COROUTINE: ClassVar[str] = "coroutine"
    ASYNC_GENERATOR: ClassVar[str] = "async generator"
    GENERATOR: ClassVar[str] = "generator"
    FUNCTION: ClassVar[str] = "function"

    def __init__(self, call: Callable[..., Any], path_names: FrozenSet[str] = frozenset()) -> None:
        # Any: a dependant may take and return anything.
        self.call: Callable[..., Any] = call
        self.kind: str = Dependant.kind_of(call)
        self.fields: List[Field] = []
        self.dependencies: List[Tuple[str, "Dependant", bool]] = []
        self.request_names: List[str] = []
        self.websocket_names: List[str] = []
        signature = inspect.signature(call, eval_str=True)
        for parameter in signature.parameters.values():
            self.add(parameter, path_names, call)

    @classmethod
    def kind_of(cls, call: Callable[..., Any]) -> str:
        """How ``call`` is called: one of the class's kind constants."""
        target: Any = call
        if not (inspect.isfunction(call) or inspect.ismethod(call) or inspect.isclass(call) or isinstance(call, functools.partial)):
            target = getattr(call, "__call__", call)
        if inspect.isasyncgenfunction(target):
            return Dependant.ASYNC_GENERATOR
        if inspect.isgeneratorfunction(target):
            return Dependant.GENERATOR
        if inspect.iscoroutinefunction(target):
            return Dependant.COROUTINE
        return Dependant.FUNCTION

    def add(self, parameter: inspect.Parameter, path_names: FrozenSet[str], call: Callable[..., Any]) -> None:
        name = parameter.name
        where = f"parameter {name!r} of {getattr(call, '__qualname__', call)!r}"
        if parameter.kind in (inspect.Parameter.VAR_POSITIONAL, inspect.Parameter.VAR_KEYWORD, inspect.Parameter.POSITIONAL_ONLY):
            raise TypeError(f"{where}: only parameters that can be passed by name are supported")
        annotation = parameter.annotation
        base = annotation
        marker: Optional[object] = None
        if typing.get_origin(annotation) is typing.Annotated:
            base = typing.get_args(annotation)[0]
            for metadata in annotation.__metadata__:
                if isinstance(metadata, (Param, Depends)):
                    marker = metadata
            if isinstance(marker, Param) and not marker.required():
                raise TypeError(f"{where}: give the default as the parameter's default, not inside Annotated")
        default = parameter.default
        if isinstance(default, (Param, Depends)):
            if marker is not None:
                raise TypeError(f"{where}: marked both in Annotated and as its default")
            marker = default
            default = default.default if isinstance(default, Param) else Param.MISSING

        if isinstance(marker, Depends):
            dependency = marker.dependency if marker.dependency is not None else base
            if dependency is inspect.Parameter.empty or not callable(dependency):
                raise TypeError(f"{where}: Depends() needs a callable or an annotation to call")
            self.dependencies.append((name, Dependant(dependency, path_names), marker.use_cache))
            return
        if isinstance(base, type) and issubclass(base, soyokaze.Request):
            self.request_names.append(name)
            return
        if base is WebSocketConnection:
            self.websocket_names.append(name)
            return

        if isinstance(marker, Param):
            source = marker.source
        elif name in path_names:
            source = "path"
        elif Dependant.is_structured(base):
            source = "body"
        else:
            source = "query"

        key = name
        if isinstance(marker, Param) and marker.alias is not None:
            key = marker.alias
        elif source == "header" and (not isinstance(marker, Header) or marker.convert_underscores):
            key = name.replace("_", "-")
        if source == "path":
            if key not in path_names:
                raise TypeError(f"{where}: the path template has no parameter {key!r}")
            default = Param.MISSING
        self.fields.append(Field(name, key, source, annotation, default, embed=isinstance(marker, Body) and marker.embed))

    @classmethod
    def strip(cls, annotation: Any) -> Any:
        """``annotation`` without ``Annotated`` and without ``None`` in a union."""
        # Any: a type.
        while True:
            origin = typing.get_origin(annotation)
            if origin is typing.Annotated:
                annotation = typing.get_args(annotation)[0]
                continue
            if origin is typing.Union or origin is types.UnionType:
                choices = [choice for choice in typing.get_args(annotation) if choice is not type(None)]
                if len(choices) == 1:
                    annotation = choices[0]
                    continue
            if isinstance(annotation, typing.NewType):
                annotation = annotation.__supertype__
                continue
            return annotation

    @classmethod
    def is_sequence(cls, annotation: Any) -> bool:
        """Whether ``annotation`` names a list, tuple or set."""
        stripped = cls.strip(annotation)
        return typing.get_origin(stripped) in Converter.SEQUENCES or stripped in Converter.SEQUENCES

    @classmethod
    def is_structured(cls, annotation: Any) -> bool:
        """Whether ``annotation`` names a dataclass, a mapping, or a sequence of them."""
        stripped = cls.strip(annotation)
        origin = typing.get_origin(stripped)
        if origin is typing.Union or origin is types.UnionType:
            return any(cls.is_structured(choice) for choice in typing.get_args(stripped))
        if origin in Converter.MAPPINGS or stripped in Converter.MAPPINGS:
            return True
        if isinstance(stripped, type) and dataclasses.is_dataclass(stripped):
            return True
        if origin in Converter.SEQUENCES:
            return any(cls.is_structured(argument) for argument in typing.get_args(stripped) if argument is not Ellipsis)
        return False

    @classmethod
    def mentions(cls, annotation: Any, wanted: type) -> bool:
        """Whether ``wanted`` appears anywhere in ``annotation``."""
        if annotation is wanted:
            return True
        return any(cls.mentions(argument, wanted) for argument in typing.get_args(annotation))

    def all_fields(self) -> Iterator[Field]:
        """Every field of this dependant and of its dependencies."""
        yield from self.fields
        for _, dependant, _ in self.dependencies:
            yield from dependant.all_fields()

    def uses_websocket(self) -> bool:
        return bool(self.websocket_names) or any(dependant.uses_websocket() for _, dependant, _ in self.dependencies)

    def embeds_body(self) -> bool:
        """Whether the body is an object holding each body parameter by name."""
        body = [field for field in self.all_fields() if field.source == "body"]
        return len(body) > 1 or any(field.embed for field in body)

    async def resolve(self, context: RequestContext, use_cache: bool = True) -> Any:
        """The result of calling this dependant for the request, shared
        within the request when ``use_cache`` is set."""
        # Any: whatever the call returns.
        if use_cache and self.call in context.cache:
            return context.cache[self.call]
        value = await self.solve(context)
        if use_cache:
            context.cache[self.call] = value
        return value

    async def solve(self, context: RequestContext) -> Any:
        """Reads every parameter, then calls.

        Raises :class:`RequestValidationError` with every issue found in
        this dependant and its dependencies, without calling any of them
        whose own parameters failed.
        """
        # Any: whatever the call returns.
        values: Dict[str, Any] = {}
        issues: List[Issue] = []
        for name, dependant, use_cache in self.dependencies:
            try:
                values[name] = await dependant.resolve(context, use_cache)
            except RequestValidationError as error:
                issues.extend(error.issues)
        for field in self.fields:
            try:
                values[field.name] = await field.read(context)
            except RequestValidationError as error:
                issues.extend(error.issues)
        if issues:
            raise RequestValidationError(issues)
        for name in self.request_names:
            values[name] = context.request
        for name in self.websocket_names:
            values[name] = context.websocket
        return await self.invoke(values, context)

    async def invoke(self, values: Dict[str, Any], context: RequestContext) -> Any:
        # Any: whatever the call returns.
        if self.kind == Dependant.COROUTINE:
            return await self.call(**values)
        # The exit of a dependency with yield never suppresses the exception
        # it is given: one that caught it without raising again would leave
        # the request with no response at all. The exception goes on to the
        # exception handlers, whatever the dependency did with it.
        if self.kind == Dependant.ASYNC_GENERATOR:
            asynchronous = contextlib.asynccontextmanager(self.call)(**values)
            value = await asynchronous.__aenter__()

            async def leave_asynchronous(kind: Optional[Type[BaseException]], error: Optional[BaseException], traceback: Optional[TracebackType]) -> bool:
                await asynchronous.__aexit__(kind, error, traceback)
                return False

            context.stack.push_async_exit(leave_asynchronous)
            return value
        if self.kind == Dependant.GENERATOR:
            manager = contextlib.contextmanager(self.call)(**values)
            value = await asyncio.to_thread(manager.__enter__)

            async def leave(kind: Optional[Type[BaseException]], error: Optional[BaseException], traceback: Optional[TracebackType]) -> bool:
                await asyncio.to_thread(manager.__exit__, kind, error, traceback)
                return False

            context.stack.push_async_exit(leave)
            return value
        return await asyncio.to_thread(self.call, **values)

    def __repr__(self) -> str:
        return f"Dependant({getattr(self.call, '__qualname__', self.call)!r})"
