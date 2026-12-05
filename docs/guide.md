# Guide

## An application

```python
from akikaze import Akikaze

app = Akikaze()

@app.get("/")
async def root() -> dict:
    return {"hello": "world"}
```

Run it with the `akikaze` command, which imports `main.py` from the current
directory and serves `app` from it:

```bash
akikaze main:app --host 127.0.0.1 --port 8000
```

The command stops on `SIGINT` (Ctrl+C) or `SIGTERM`, closing the server and
finishing the lifespan. See [Serving](#serving) for every option, listening on
several addresses and Unix domain sockets, and reloading on changes.

## Routes

`app.get`, `post`, `put`, `patch`, `delete`, `options` and `head` add a route
for one method; `app.route(path, methods=[...])` for several. Each takes
`status_code=`, `response_class=`, `dependencies=` and `name=`.
`app.add_route(path, callback=..., methods=...)` is the form without a
decorator.

- A route for `GET` also answers `HEAD`; Soyokaze leaves the body out. A
  route added for `HEAD` itself is used for `HEAD` instead, whatever the order.
- `status_code` is a final status, 200 to 599; a `1xx` raises `ValueError`
  (RFC 9110 §15.2).
- Methods are written as on the wire: `"POST"`, or `soyokaze.Method.POST`.
  Method names are case-sensitive (RFC 9110 §9.1), so `"post"` raises
  `ValueError` when the route is added rather than never matching.
- A path with no route is answered `404`. A path with routes for other methods
  is answered `405` with an `Allow` field listing them.

### Path templates

```python
@app.get("/users/{user_id}/files/{rest:path}")
async def file(user_id: int, rest: str) -> str:
    ...
```

- `{name}` takes one whole segment, which must not be empty. Text and a
  parameter cannot share a segment: `/files/{name}.txt` is refused.
- `{name:path}` may be the last segment and takes the rest of the path, `/`
  included; it may be empty.
- Each segment is percent-decoded before matching, so `/files/a%2Fb` gives
  `name == "a/b"`. Text in a template is decoded too. A path that does not
  decode as UTF-8 is answered `400`.
- A path with a dot segment (`.` or `..`, also encoded or behind an encoded
  `/`) is answered `400`, so a `{name:path}` value never holds one. Validate
  it anyway before using it as a file name.
- `OPTIONS *` is answered `204`.
- `/items` and `/items/` are different paths. Nothing redirects between them.
- Routes without parameters are found first, whatever order they were added
  in: `/users/me` is served by its own route even if `/users/{user_id}` came
  first. Routes with parameters are tried in the order they were added.

### Routers

```python
from akikaze import Router

router = Router(prefix="/items", dependencies=[Depends(verify_token)])

@router.get("/{item_id}")
async def read_item(item_id: int) -> dict: ...

app.include_router(router, prefix="/api")   # served at /api/items/{item_id}
```

`include_router` copies the routes as they are then; routes added to the
router later are not served. Prefixes start with `/` and do not end with one.

## Parameters

Each parameter of an endpoint is read from the request and converted to its
annotation:

1. `Depends(...)`: the result of a dependency (see below).
2. Annotated as `Request` (Akikaze's or `soyokaze.Request`): the request.
3. Annotated as `soyokaze.WebSocketConnection`: the socket (WebSocket routes only).
4. Marked with `Path`, `Query`, `Header`, `Cookie`, `Body` or `Form`: from there.
5. Named in the path template: the path parameter.
6. Annotated as a dataclass, a mapping, or a list of them: the JSON body.
7. Anything else: a query parameter.

A marker is the parameter's default, or goes in `Annotated`:

```python
from typing import Annotated, List, Optional
from akikaze import Cookie, Header, Query

@app.get("/search")
async def search(
    q: str,                                   # required query parameter
    limit: int = 10,                          # optional, with a default
    tag: List[str] = Query([]),               # ?tag=a&tag=b
    page: Annotated[int, Query(alias="p")] = 1,
    user_agent: Optional[str] = Header(None), # reads User-Agent
    session: Optional[str] = Cookie(None),
) -> dict: ...
```

- A parameter without a default is required. With `Annotated`, the default is
  the parameter's own default; a default inside the marker is refused.
- `alias=` reads a different name. `Header` turns `_` into `-` unless
  `convert_underscores=False`; header names are case-insensitive.
- A list type collects every value given under the name, for query
  parameters, headers and form fields.
- Mistakes in a signature (`*args`, `Path()` for a name the template lacks, a
  body read both as JSON and as a form) raise `TypeError` when the route is
  added.

### Conversion

Text and JSON values are converted to:
`str`, `int`, `float`, `bool`, `bytes`, `decimal.Decimal`, `uuid.UUID`,
`datetime.datetime`, `datetime.date`, `datetime.time`, `Enum` subclasses,
`Optional`, `Union` (tried left to right), `Literal`, `NewType`, `Any`,
`list`, `tuple`, `set`, `frozenset`, `dict`, and dataclasses, nested in any
way. Any other class takes only its own instances. An annotation that is not
a type (an unresolved name, a `TypeVar`) raises `TypeError` when the route is
added.

- `int` takes `5`, `"5"` and `5.0`, but not `true`, `"5.5"` or `"1_000"`.
- `float` takes numbers and numeric text, but not `NaN` or infinities.
- `bool` takes `true`/`false`, `1`/`0`, and the text `true`, `1`, `yes`,
  `on`, `false`, `0`, `no`, `off` in any case.
- `str` takes only text: the JSON number `5` is not a string.
- A dataclass is built from an object. Missing fields with defaults take
  them; unknown members are ignored.

Every problem is reported, not only the first:

```json
{"detail": [
  {"loc": ["query", "limit"], "msg": "Input should be a valid integer", "type": "int_parsing"},
  {"loc": ["body", "items", 2, "price"], "msg": "Field required", "type": "missing"}
]}
```

`Converter.convert(value, annotation)` is the same conversion on its own; it
raises `ValidationError`.

### Bodies

A body parameter reads the body as JSON (`Content-Type` absent,
`application/json`, or any `+json` type; another type is answered `415`).
The body must be UTF-8 (RFC 8259 §8.1). `NaN`, `Infinity`, numbers longer
than Python's digit limit and arrays or objects nested deeper than
`Akikaze(json_max_depth=...)` (512 by default) are answered `422`. A body with a `Content-Encoding` other than
`identity` is answered `415` with `Accept-Encoding: identity`, for forms too:
it is not decoded. With
one body parameter, the whole body is its value. With several, or with
`Body(embed=True)`, the body is an object holding each under its name:

```python
@app.put("/items/{item_id}")
async def update(item_id: int, item: Item, importance: int = Body()) -> dict: ...
# {"item": {...}, "importance": 5}
```

`Form()` reads a field of a URL-encoded or `multipart/form-data` body. Annotate
it as `FormField` to receive the field itself, for uploaded files:

```python
from akikaze import Form, FormField

@app.post("/upload")
async def upload(title: str = Form(), file: FormField = Form()) -> dict:
    return {"title": title, "name": file.filename, "size": len(file.value)}
```

Form issues are located as `["body", name]`, as FastAPI does. A request
with no body and no `Content-Type` is an empty form, so optional fields take
their defaults. A form of another media type is answered `415`, one past
`Akikaze(form_limits=soyokaze.MultipartLimits(...))` `413`, and one that does
not parse `400`. The size of any body is also bounded by Soyokaze's
`Limits`.

## Dependencies

```python
from akikaze import Depends

async def paging(skip: int = 0, limit: int = 10) -> dict:
    return {"skip": skip, "limit": limit}

@app.get("/items")
async def items(page: dict = Depends(paging)) -> dict: ...
```

- A dependency's parameters are read like an endpoint's, and may depend on
  further dependencies.
- Within one request each dependency runs once and its result is shared;
  `Depends(f, use_cache=False)` runs it every time it is named.
- `Depends()` without an argument calls the annotation, so
  `paging: Paging = Depends()` builds a `Paging` from the request.
- A dependency that `yield`s gives the yielded value, and the code after
  `yield` runs once the endpoint has returned or raised. An exception from the
  endpoint is raised at the `yield`, so `try`/`except`/`finally` around it
  works. Catching it there does not stop it: it still reaches the exception
  handlers, so the request is always answered. This runs before the response is sent, so a streamed body is still
  being sent after it.
- `dependencies=[Depends(f)]` on a route, a router, `include_router` or the
  application runs `f` before the endpoint, for what it checks; its result is
  not passed on. They run application first, then the router's, then the
  route's.

Functions that are not `async` (endpoints and dependencies alike) run in a
worker thread with `asyncio.to_thread`, so a blocking call in one does not
stop other requests.

## Responses

What an endpoint returns becomes the response:

- A `soyokaze.Response` (`PlainTextResponse`, `HTMLResponse`,
  `FileResponse`, `RedirectResponse`, ...) is sent as it is.
- Anything else is sent as JSON with the route's `status_code` (200 by
  default). Dataclasses become objects, enumerations their values, `UUID` and
  `Decimal` text, dates ISO 8601 text, tuples and sets arrays; a float that is
  not finite becomes `null`. A value that cannot be encoded raises `TypeError`,
  which is answered `500`. `Encoder.encodable(value)` is this conversion on
  its own.
- With `response_class=HTMLResponse` (or any callable taking the value and
  `status_code=`), the value is passed to it instead.
- With a `status_code` that has no content (`1xx`, `204`, `304`), an empty
  response is sent whatever is returned.

## Errors

`raise HTTPException(status_code, detail, headers)` answers with
`{"detail": detail}`; `status_code` is 200 to 599. A request whose parameters do not fit is answered `422`
through `RequestValidationError`. Both can be handled differently:

```python
@app.exception_handler(HTTPException)
async def http_error(request: Request, error: HTTPException) -> Response:
    return PlainTextResponse(str(error.detail), status_code=error.status_code)
```

The handler for the nearest class in the exception's MRO is used. An exception
with no handler reaches Soyokaze, which answers a bare `500` and prints the
traceback; its text is never sent.

## Middleware

```python
@app.middleware("http")
async def timing(request: Request, call_next: Handler) -> Response:
    start = time.monotonic()
    response = await call_next(request)
    response.headers.append("server-timing", f"app;dur={(time.monotonic() - start) * 1000:.1f}")
    return response
```

The middleware added last runs outermost. Exception handlers run inside every
middleware, so middleware sees `404`s, `422`s and handled errors as responses.
`request.scope` is a dictionary for passing values to the endpoint. Middleware
runs for HTTP requests only, not for WebSocket routes.

## WebSocket

```python
from soyokaze import CloseCode
from akikaze import WebSocketConnection, WebSocketException

@app.websocket("/chat/{room}")
async def chat(socket: WebSocketConnection, room: str, token: str) -> None:
    if token != "secret":
        raise WebSocketException(CloseCode.POLICY_VIOLATION, "bad token")
    while (message := await socket.read()) is not None:
        await socket.write(f"{room}: {message}")
```

- Parameters are read from the request that opened the socket, as for HTTP
  routes (there is no body). Dependencies work too.
- A request that does not fit, or an `HTTPException` from a dependency,
  closes the socket with `1008`, and a `WebSocketException` with its code and
  reason. The code is a `soyokaze.CloseCode` (1000 to 1011): Soyokaze's
  Python binding cannot send the application range 4000 to 4999 yet, so
  `WebSocketException(4001)` raises `ValueError`. The socket is closed when the
  endpoint returns.
- A handshake to a path with no WebSocket route is refused and answered like
  any other request (`404`, or `405` when an HTTP route is there).
- As in Soyokaze, handshakes from pages on other hosts are refused with `403`
  unless `Akikaze(websocket_any_origin=True)`; an application that sets it
  checks `Origin` itself.

## Lifespan

```python
@contextlib.asynccontextmanager
async def lifespan(app: Akikaze) -> AsyncIterator[None]:
    app.database = await connect()
    yield
    await app.database.close()

app = Akikaze(lifespan=lifespan)
```

`serve`, `serve_until_signalled`, `run` and the `akikaze` command enter it
before the server starts and leave it after the server has closed, also when
stopped by a signal or by cancelling, and when the ports cannot be bound.

## Serving

### Where to listen

An application listens on any number of *binds*:

| Bind | Meaning |
|---|---|
| `tcp://127.0.0.1:8000`, `127.0.0.1:8000` | TCP: HTTP/1.1, and HTTP/2 over TLS. |
| `tcp://[::]:8000` | IPv6 addresses go in brackets. `::` is every interface, over IPv4 and IPv6. |
| `quic://[::]:8443` | UDP carrying QUIC: HTTP/3. Needs TLS. |
| `unix:/run/app.sock` | A Unix domain socket: HTTP/1.1 and HTTP/2, for a reverse proxy on the same machine. |

The host and the port are always written out. The host is an IP address:
Soyokaze does not resolve names, so `localhost:8000` is refused (write
`127.0.0.1:8000` or `[::1]:8000`), as is an IPv6 zone (`fe80::1%en0`). Port
`0` takes a free port the kernel chooses; the command logs the one it got.

```bash
akikaze main:app -b tcp://[::]:443 -b quic://[::]:443 -b unix:/run/app.sock --certificate cert.pem --key key.pem
```

The same place named twice is refused rather than bound twice. A Unix
domain socket is created with mode `0660` (its owner and group may connect;
`--uds-mode` sets another, `666` for a reverse proxy running as another user
in another group) and removed when the server stops. A socket file left by a process that
stopped without removing it is replaced; one that a running server listens
on is not.

### The command

| Option | Meaning |
|---|---|
| `--bind`, `-b BIND` | Listen on `BIND` (repeatable). |
| `--uds PATH` | Listen on a Unix domain socket (repeatable); the same as `-b unix:PATH`. |
| `--host`, `--port` | One TCP bind, `127.0.0.1` and `8000` by default. Used when no `--bind` or `--uds` is given, or when either of these is. |
| `--http3` | Also serve HTTP/3 on the UDP port of `--host` and `--port`. With `--bind`, write `quic://HOST:PORT` instead. |
| `--certificate`, `--key` | PEM files; serve over TLS, which also offers HTTP/2. Required for QUIC. |
| `--shutdown-timeout SECONDS` | How long stopping lets requests finish before aborting them (30 by default; 0 waits as long as they take). |
| `--no-access-log` | Do not log each request. |
| `--no-server-header` | Send no `Server: Soyokaze` field on a response the application gave no `Server`. One the application sets is sent either way. |
| `--uds-mode MODE` | The file mode, in octal, Unix domain sockets are bound at (`660` by default). |
| `--workers N` | Serve with `N` processes; see below. |
| `--fd KIND:FD` | Serve a socket this process inherited open on descriptor `FD`: `tcp`, `unix` or `quic` (repeatable); see below. |
| `--forwarded-allow-ips LIST` | The reverse proxies whose `X-Forwarded-For`, `-Proto` and `-Host` are believed; see [Behind a reverse proxy](#behind-a-reverse-proxy). |
| `--ready-fd FD` | Write one byte to file descriptor `FD` and close it once every bind listens: how a supervising program learns the server is up. |
| `--stop-fd FD` | Stop, as on `SIGTERM`, when file descriptor `FD` (the read end of a pipe) reaches end of file: the server stops when the program holding the other end goes, however it went. |
| `--reload` | Restart when files change; see below. |
| `--reload-dir DIR` | A directory to watch (repeatable; the current directory by default). |
| `--reload-include PATTERN` | A file name pattern to watch (repeatable; `*.py` by default). |
| `--reload-exclude PATTERN` | A file or directory name pattern to skip (repeatable; `.*`, `__pycache__`, `node_modules`, `*.pyc` and `*~` by default). |
| `--reload-interval SECONDS` | How often to look for changes (0.5 by default). |

Exit statuses: `0` stopped by a signal, `1` the application could not be
imported or raised (its traceback is printed), `2` the options are wrong or a
certificate file cannot be read, `3` a bind failed.

### Reloading

```bash
akikaze main:app --reload
```

With `--reload`, the command runs the application in a child process and
watches the files. When one changes (once writing has settled, so that a
`git checkout` of many files is one restart), a new process is started with
the new code. The new process is what serves once it listens:

- Where the platform lets two processes listen on one port, the new process
  starts while the old one still serves, and the old one stops only once the
  new one listens. No request is refused while restarting, and when the new
  code does not start (a syntax error, say), the old process goes on serving
  and the error is printed.
- Where it does not (macOS, where Soyokaze does not set `SO_REUSEPORT`), the
  first restart finds out, and from then on the old process is stopped first.
  Requests that arrive while the new process starts are refused, and broken
  code leaves nothing serving until the next change. Unix domain sockets are
  always restarted this way, since a socket path takes one listener.

Every process stops as on `SIGTERM`: it finishes its requests and leaves the
lifespan, so a lifespan runs once per restart. Ctrl+C stops the command; a
second Ctrl+C kills processes that are still finishing or starting. If the
command itself is killed, its server processes stop on their own (they are
started with `--stop-fd`), rather than going on holding the ports.

The files are polled (one `stat` per watched file per interval) rather than
watched with inotify, kqueue or FSEvents: it needs no dependency and works on
every filesystem, network mounts included. Narrow `--reload-dir` in a large
tree. Reloading is for development: in production, restart the service
instead.

### Several processes

```bash
akikaze main:app --uds /run/app.sock --workers 4
```

Python runs one thread of Python code at a time in a process, so one process
answers as many requests as one core lets its handlers. With `--workers N`, the
command binds every bind itself, then starts `N` processes that inherit the
sockets (as `--fd`) and accept from them, so the kernel hands each connection
to whichever process is free. This is the only way several processes can serve
one Unix domain socket, which takes one listener, and it needs no
`SO_REUSEPORT` on TCP. The supervising process imports nothing and serves
nothing.

- Every worker imports the application and enters its lifespan, so a lifespan
  runs once per worker.
- A worker that exits after it listened is replaced. A replacement that exits
  before it listens is not tried again, so a failure that keeps recurring does
  not turn into a loop of restarts; once no worker is left the command exits
  with `1`. A worker that cannot start when the command starts stops the rest,
  and the command exits with its status (`1` for code that cannot be imported).
- `SIGINT` or `SIGTERM` stops every worker as `SIGTERM` stops one (finishing
  requests, leaving the lifespan); a second one kills them. If the command is
  killed, the workers stop on their own (`--stop-fd`).
- Not with `--reload`, which restarts one process, and not with a QUIC bind:
  every packet of a QUIC connection has to reach the process that holds its
  state, which processes sharing one UDP socket do not ensure.

`--fd KIND:FD` serves a socket the process was handed open, which is how each
worker is started. A service manager that opens sockets (systemd's socket
activation, say) can start the command with it too. The socket is checked
against `KIND` rather than trusted.

### Behind a reverse proxy

A request that came through a reverse proxy arrives from the proxy, which says
whom it came from in `X-Forwarded-For` (and the protocol and host in
`X-Forwarded-Proto` and `-Host`). Anybody can write those fields, so they count
only from proxies you name:

```bash
akikaze main:app --uds /run/app.sock --forwarded-allow-ips unix
akikaze main:app --port 8000 --forwarded-allow-ips 127.0.0.1,10.0.0.0/8
```

`LIST` is addresses and networks separated by commas, `unix` for a peer on a
Unix domain socket, or `*` for every peer (only for a server nothing but the
proxy can reach). In code, `Akikaze(trusted_proxies=soyokaze.TrustedProxies([...], unix=True))`
does the same, and the option replaces it.

`request.remote()` is whom the request came from: a
`soyokaze.forwarded.ForwardedClient` with `address`, `port`, `proto` and `host`,
read back through the trusted proxies only, or the peer itself when none of
them forwarded it. `address` is `None` for a peer on a Unix domain socket that
no trusted proxy forwarded.

### From Python

```python
app.run()                                            # tcp://127.0.0.1:8000
app.run("tcp://[::]:8000", "unix:/run/app.sock", config=soyokaze.ServerConfig(shutdown_timeout=10))
```

`app.run(*binds, config=...)` serves until `SIGINT` or `SIGTERM`. (It took
`host` and `port` before; `app.run("0.0.0.0", 8000)` is now
`app.run("tcp://0.0.0.0:8000")`.)
`await app.serve_until_signalled(binds, config)` does so on an event loop you
run, and `await app.serve(binds, config)` serves until its task is cancelled.
A bind is a `Bind` (`Bind.TCP(8000, "::")`, `Bind.QUIC(...)`, `Bind.UDS(path)`),
its text, or a `soyokaze.Port`, which listens on `config.address`. `ready=` is
called with the `Serving` once every bind listens; `serving.bound()` lists the
binds with the ports actually bound. A bind that cannot be listened on raises
`BindError` (with Soyokaze's error as its cause), after the binds already
listening are closed.

`Serving.open(binds, config)` binds without serving and keeps the sockets
open (an `Opened`) for processes to inherit, and `Serving.adopt(handler,
inherited, config)` serves sockets handed over as `Inherited`; `Workers` runs
the processes of `--workers`. `Serving.start(handler, binds, config)` is the part that listens, for any
`soyokaze.Handler`: Soyokaze binds every port of one server to one address,
so it starts a server for each host. An application is a `soyokaze.Handler`,
so `soyokaze.Server(config).serve(app, ports)` serves it too (without the
lifespan, which only `serve` and `run` enter).

`Watcher` (which files changed) and `Reloader` (run a command again on
changes) are the parts of `--reload`, usable on their own.
