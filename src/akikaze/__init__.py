"""A FastAPI-like web framework built on Soyokaze.

::

    from akikaze import Akikaze

    app = Akikaze()

    @app.get("/items/{item_id}")
    async def read_item(item_id: int, q: Optional[str] = None) -> dict:
        return {"item_id": item_id, "q": q}

Run it with ``akikaze module:app`` (``--reload`` to restart on changes), or
``app.run()``.
"""

from soyokaze import FileResponse, FormField, HTMLResponse, JSONResponse, MarkdownResponse, PlainTextResponse, RedirectResponse, Response, WebSocketConnection

from .app import Akikaze, ExceptionHandler, Lifespan
from .bind import Bind, Inherited
from .convert import Converter, Encoder
from .dependant import Dependant, Field, RequestContext
from .exceptions import HTTPException, Issue, RequestValidationError, ValidationError, WebSocketException
from .params import Body, Cookie, Depends, Form, Header, Param, Path, Query
from .pattern import PathPattern
from .reload import Reloader, Watcher
from .routing import Route, Router, WebSocketRoute
from .serving import BindError, Opened, Serving
from .workers import Workers
from .types import Handler, Middleware, Request, WebSocketHandler

__all__ = [
    "Akikaze", "ExceptionHandler", "Lifespan",
    "Bind", "BindError", "Inherited", "Opened", "Serving",
    "Reloader", "Watcher", "Workers",
    "Converter", "Encoder",
    "Dependant", "Field", "RequestContext",
    "HTTPException", "Issue", "RequestValidationError", "ValidationError", "WebSocketException",
    "Body", "Cookie", "Depends", "Form", "Header", "Param", "Path", "Query",
    "PathPattern",
    "Route", "Router", "WebSocketRoute",
    "Handler", "Middleware", "Request", "WebSocketHandler",
    "FileResponse", "FormField", "HTMLResponse", "JSONResponse", "MarkdownResponse", "PlainTextResponse", "RedirectResponse", "Response", "WebSocketConnection",
]
