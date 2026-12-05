# Architecture

Akikaze is a thin layer: Soyokaze parses, frames and sends HTTP; Akikaze
matches a route, reads its parameters, calls it, and turns what it returns
into a `soyokaze.Response`.

## Modules

| Module | Holds |
|---|---|
| `types.py` | `Request` (`soyokaze.Request` plus `scope` and `path_params`) and the `Handler`/`Middleware` aliases. |
| `pattern.py` | `PathPattern`: parsing templates, splitting and decoding paths, matching. |
| `convert.py` | `Converter` (value → annotated type) and `Encoder` (value → JSON-able). Usable on their own. |
| `params.py` | The markers `Path`, `Query`, `Header`, `Cookie`, `Body`, `Form`, `Depends`. |
| `dependant.py` | `Dependant` (a callable's parameters, worked out once), `Field` (one parameter), `RequestContext` (per-request state). |
| `routing.py` | `Route`, `WebSocketRoute`, `Router` (adding, prefixes, matching). |
| `exceptions.py` | `HTTPException`, `WebSocketException`, `ValidationError`, `RequestValidationError`, `Issue`. |
| `app.py` | `Akikaze`: a `Router` and a `soyokaze.Handler`; middleware, exception handlers, lifespan, `serve`/`run`. |
| `bind.py` | `Bind`: a transport and an address (`tcp://`, `quic://`, `unix:`), parsed and written as text. |
| `serving.py` | `Serving`: any `soyokaze.Handler` on any binds, as one thing to close; `BindError`. |
| `reload.py` | `Watcher` (polls for changed files) and `Reloader` (runs a command again when they change). |
| `cli.py` | The `akikaze` command. |

## A request

1. Soyokaze calls `Akikaze.on_request` on the event loop `serve` was awaited
   from. The `soyokaze.Request` becomes an Akikaze `Request` with
   `Request.of`, which shares its headers and body rather than copying them.
2. The middleware chain runs; innermost is `Akikaze.dispatch`. The chain is
   rebuilt once when middleware is added, not per request.
3. `dispatch` splits the path into decoded segments, finds the route
   (`Router.match`), and calls `Route.handle`. Any exception it raises is
   looked up in the exception handlers by MRO; one without a handler goes on
   to Soyokaze (bare `500`).
4. `Route.handle` opens an `AsyncExitStack` (for `yield` dependencies),
   resolves the route's guard dependencies, then the endpoint's `Dependant`,
   and converts the result in `Route.respond`.

## Decisions

### Signatures are analysed when a route is added

`Dependant.__init__` reads the signature with `inspect.signature(...,
eval_str=True)` and decides once where each parameter comes from. A request
only reads values and converts them. This keeps per-request work small and
makes mistakes (a `Path()` the template lacks, `*args`, JSON body and form
together, a lowercase method) fail at import time instead of at the first
request.

### Dataclasses rather than Pydantic

The project depends only on Soyokaze (and nercone-modern for the CLI).
`Converter` covers the types an HTTP API usually needs and reports issues in
the same `{"loc", "msg", "type"}` shape FastAPI does, so clients see the same
errors. Considered: depending on Pydantic (large, compiled, and a second
validation model next to Soyokaze's types); `typing.get_type_hints` on every
call (slow, so dataclass hints are cached in `Converter.hints`).

Conversion is deliberately strict where laxness hides bugs: `bool` is not an
`int`, a JSON number is not a `str`, `int` refuses `"1_000"` and whitespace
(which Python's `int()` would accept), and non-finite floats are refused,
since JSON cannot carry them back.

### Path matching is per segment, after decoding each segment

Starlette decodes the whole path first, so `%2F` becomes a separator and a
parameter can never hold `/`. Splitting first and decoding each segment keeps
`%2F` as data (RFC 3986 §2.2). A parameter takes a whole segment, and only
`:path` exists, because types come from annotations and a template should be
readable without knowing regex rules. Templates are compared to decoded
segments, so `/café` matches `/caf%C3%A9`.

### Static routes before parameter routes

Static routes live in a dictionary keyed by their segments, so most lookups
are one hash. They are checked before parameter routes, which removes
FastAPI's well-known ordering trap (`/users/{id}` added before `/users/me`).
Parameter routes keep their order. When the path matches but the method does
not, the methods of every matching route are gathered for `Allow` (RFC 9110
§15.5.6 requires it on `405`).

### Methods are validated, not normalised

Soyokaze knows nine methods and parses names case-sensitively, as RFC 9110
§9.1 says. Upper-casing `"get"` silently would hide a typo-class mistake, and
leaving it would make a route that never matches; refusing it with
`ValueError` is the predictable choice. `GET` routes also take `HEAD`;
Soyokaze drops the body of a `HEAD` response.

### Sync callables run in a thread

An ordinary function endpoint or dependency runs through `asyncio.to_thread`,
as FastAPI does, so a blocking call does not stall the event loop that every
request of the server shares. The thread pool is asyncio's default executor.

### Cancellation stops `serve` cleanly

`serve` waits on an event that is never set; cancelling its task is how it is
stopped (Ctrl+C under `asyncio.run` does this). It catches the
`CancelledError`, closes the server and leaves the lifespan as on a normal
exit, then re-raises. Without that, a lifespan written as FastAPI's are (code
after a bare `yield`) would have its shutdown skipped, since the cancellation
would be thrown in at the `yield`.

### Signals

`serve_until_signalled` (used by `run` and the command) installs handlers for
`SIGINT` and `SIGTERM` that cancel the serving task, then swallows that one
cancellation. Relying on `asyncio.run`'s own Ctrl+C handling was not enough:
`SIGTERM` (what systemd and container runtimes send) would kill the process
without closing the server or finishing the lifespan, and a process a shell
starts in the background inherits `SIGINT` as ignored, so Ctrl+C-equivalent
signals did nothing at all.

### Hostile input is a 4xx, not a 500

Every way a client can make conversion fail is a `ValidationError`
(`422`) or an `HTTPException`: integers past `sys.get_int_max_str_digits()`,
float overflow, JSON nesting past `json_max_depth`, `NaN`/`Infinity`
(refused by `parse_constant`, RFC 8259 §6). A 500 prints a traceback, so
leaving any of these as a 500 would let a client fill the logs.

JSON nesting is bounded by Akikaze itself (`Akikaze(json_max_depth=...)`,
512 by default), not by the parser. Up to Python 3.13 the C parser raised
`RecursionError` at the recursion limit (about 1000), and that was the bound.
Python 3.14 checks the C stack instead, so the depth it parses depends on the
machine: 100000 nested arrays were parsed on a GitHub Actions runner but
refused on macOS and in a `python:3.14-slim` container (8 MiB stack). The
bound a client meets must not change with the interpreter or the host, and a
value that deep can still fail later in recursive Python code (conversion,
encoding) as a 500. So `RequestContext.json_depth` measures the depth before parsing,
without recursion: it removes strings, keeps only brackets and takes the
maximum running sum. It is run only when the body has more opening brackets
than the limit, which a count finds far faster; for a 10 MB body the
measurement costs about twice the parse. 512 leaves room under Python's
recursion limit for code that walks the value. Considered: catching
`RecursionError` alone (the bound changes with the stack, as above), and
walking the parsed value (the parse has already done the deep work, and the
walk itself recurses).

The body is decoded as UTF-8 before parsing (RFC 8259 §8.1), ignoring a byte
order mark, which §8.1 allows. `json.loads` on bytes also accepts UTF-16 and
UTF-32, but measuring their depth correctly would mean detecting the encoding
the way `json` does internally, and RFC 8259 does not allow them between
systems; they are now answered `422`. So is UTF-8 that encodes a surrogate
(`ED A0 80`), which `json.loads` on bytes accepted through `surrogatepass`.

The pattern that removes strings lets a string left open run to the end of
the text. A pattern that needs the closing quote fails on an unterminated
string and is retried from every later quote, so a body of escaped quotes
(`"\"\"\"…`) took quadratic time: 80 KB blocked the event loop for about 10
seconds before the parser could refuse it.

Bodies with a content coding are refused (`415`, `Accept-Encoding:
identity`) rather than decoded: decoding would need a size bound against
decompression bombs, and reading coded octets as a form silently produced
empty fields.

Dot segments are refused (`400`) in `PathPattern.split`, before and after
decoding, because `{name:path}` joins decoded segments and `..%2F` would
otherwise become `../` in the value.

### `yield` dependencies never suppress

`contextlib`'s managers suppress an exception when the generator catches it
without raising again. Then `Route.handle` fell off its `async with` and
returned `None`, which Soyokaze answered with a bare 500 and the real status
was lost. The exits pushed on the stack therefore always return `False`.

### Status codes are checked

`HTTPException` and `Route` refuse status codes outside 200–599: a `1xx`
sent as the final response left clients waiting for the real one
(RFC 9110 §15.2). `WebSocketException` takes only `soyokaze.CloseCode`,
because Soyokaze's Python `close()` converts the code to that enum; reaching
past the binding to send 4000–4999 would rely on its internals.

### Exception handlers inside middleware

As in Starlette, `dispatch` catches exceptions, so middleware sees the
responses for `404`, `405`, `422` and handled errors. An exception without a
handler is re-raised to Soyokaze, which never sends its text.

### Body parsing

A JSON body is read once per request (`RequestContext.json_body`) however many
parameters need it. `Content-Type` absent, `application/json` or `+json`
(RFC 6839) is JSON; anything else is `415` (RFC 9110 §15.5.16) rather than
FastAPI's `422`, because the problem is the format, not the content.

### Binds carry their own host; one Soyokaze server per host

`soyokaze.ServerConfig.address` is one address for every TCP and QUIC port
of a server, so the old `run(host, port)` and `--host/--port` could listen on
one address and one port. Soyokaze itself takes any list of ports and Unix
sockets; the limit was Akikaze's. `Bind` adds the host to a port, and
`Serving.plan` makes one server per distinct host from shallow copies of the
configuration that differ only in `address`. Unix sockets have no address and
join the first server, so the common case (one host, plus sockets) is still
one server. Considered: one server per bind (needless servers and threads);
asking Soyokaze for per-port addresses (not ours to change, and the grouping
is small).

Binds are written as `scheme://host:port` with the host and port required:
an omitted host would silently mean `127.0.0.1` (Soyokaze's default), and
`8000` alone reads as "every interface" to someone used to other servers.
A bind with no host exists only for `soyokaze.Port` values, which keep their
meaning (the configuration's address).

Hosts are checked with `ipaddress` and kept in its text form. Soyokaze binds
IP addresses only (it refuses `localhost` and IPv6 zones as "the
configuration was refused", found by trying), so a name failed late, as a
bind failure, with a message about the configuration. Normalising also makes
`[0:0:0:0:0:0:0:1]` and `[::1]` one place for the duplicate check. `::` and
`0.0.0.0` are still different binds: on some systems they can be bound
together.

The same place named twice is a `ValueError`: Soyokaze sets `SO_REUSEPORT`
on some platforms, where the second bind succeeds and the kernel splits
connections between two listeners without a word.

`Serving.start` closes what it already started when a later bind fails, so
a failure never leaves a server listening that nobody holds. The failure is
raised as `BindError`, so that a caller can tell "could not listen" from
anything else the lifespan or the configuration raises: the command maps
only `BindError` to exit status 3, which the reloader reads as "the old
process holds the port". Mapping every `OSError` to 3 (as a first version
did) made a lifespan that failed to reach a database stop the working old
process.

`Serving.close` closes every server, then tries every socket file, and
raises the first failure only at the end: one file that cannot be removed
does not leave the rest behind.

### Unix socket files are removed, if still ours

Soyokaze leaves the file behind on close (and replaces a stale one at the
next bind, but refuses one a live server holds). `Serving` records the
device and inode right after binding and unlinks the path on close only if
it is still that file. Unlinking unconditionally would delete the socket of
a process that took the path over in between.

### `ready` receives a `Serving`

With several servers there is no single `ServerHandle`. `Serving` has the
same reading methods (`port`, `ports()`, `addresses()`), so code written
for a handle keeps working, and `bound()` pairs each bind with the port
actually bound. `addresses()` covers TCP and QUIC only: Soyokaze does not
report Unix sockets, which is why the command logs `bound()`.

### Repeated signals are ignored while stopping

A second `SIGINT`/`SIGTERM` used to cancel the serving task again, which
interrupted the server's close or the lifespan's exit mid-way. The reloader
made this common: Ctrl+C reaches the whole process group, so a child gets
`SIGINT` from the terminal and `SIGTERM` from the reloader. Stopping is
bounded by `shutdown_timeout` anyway; a process that must die at once gets
`SIGKILL` (the reloader's second Ctrl+C).

### Reloading restarts a process; it does not re-import

Re-importing modules into a running process (swapping the handler while the
sockets stay open) would keep connections up, but Python cannot reliably
unload a module: objects made by the old code, modules the application
imported, registrations in other libraries and C extensions all survive. A
reload that sometimes runs a mix of old and new code is worse than a slower
one, so `Reloader` starts a fresh interpreter, as uvicorn and Django do.

A fresh interpreter still reads cached bytecode. Python accepts a
timestamp-based `.pyc` when the source's modification time, truncated to
whole seconds, and its size match those recorded in it
(`importlib._bootstrap_external._validate_timestamp_pyc`). An edit that
keeps the size (`1` to `2`) saved within the same second as the previous
import therefore started the old code: the watcher saw the change (it
compares nanoseconds and the inode) but the child imported the stale
bytecode. This was found as a CI failure on Linux that did not happen on a
machine with `PYTHONDONTWRITEBYTECODE` set. So before every restart
`Reloader.forget_bytecode` removes the cache of each changed source, at every
optimization level, for the running interpreter's cache tag (the command's
children run `sys.executable`). Considered: `PYTHONDONTWRITEBYTECODE` for
the children (does not stop them from reading a stale cache written
earlier), and a fresh `PYTHONPYCACHEPREFIX` per child (recompiles the
standard library and every dependency on each restart).

The supervising process never imports the application, so it cannot be
broken by it. It learns that a child listens from a byte on a pipe
(`--ready-fd`), not from time passing: a guess either waits too long or
stops the old process before the new one listens.

Overlap first, then fall back: the new child is started while the old one
serves, which needs both to bind the same ports. Soyokaze sets
`SO_REUSEPORT` on some platforms and not on macOS (checked on Darwin 27: a
second bind of a port Soyokaze holds fails with `EADDRINUSE`, even from a
socket that sets `SO_REUSEPORT` itself). Soyokaze has no API to serve on an
inherited descriptor, so handing the listening socket from the supervisor to
each child (as gunicorn does) is not possible either. So the command exits
with a status of its own (`3`, `Reloader.UNSERVABLE`) when a bind fails, and
the reloader, seeing that from a new child while the old one listens, stops
the old one first from then on. A child failing for any other reason (a
syntax error) leaves the old one serving. Unix sockets never overlap: a path
takes one listener.

Every child gets two descriptors: `--ready-fd` (above) and `--stop-fd`, the
read end of a pipe whose write end only the reloader holds. The kernel closes
that end when the reloader exits for any reason, `SIGKILL` included, and the
child then stops as on `SIGTERM`; without it, killing the reloader left the
server holding the ports. `PR_SET_PDEATHSIG` would do the same on Linux only.
Both descriptors are made non-inheritable in the child, so a process the
application starts cannot keep the ready pipe open and hide a failed start.

The child's options are inserted after the user's arguments (so
`--no-reload` overrides their `--reload`) but before a `--`, after which
argparse reads nothing as an option.

The reloader keeps the process that is starting (`Reloader.starting`) apart
from the one serving, and checks for a stop request after every wait: a
signal during a start or a fallback restart used to leave the starting
process unstopped, or start a new one while shutting down.

Overlap has a cost where it works: for a moment two versions of the code
answer requests, and QUIC packets of existing connections may reach the new
process, which does not know them. For development that is the better
trade than refused connections.

The watcher polls (`os.walk` and `stat`) rather than using inotify, kqueue
or FSEvents: no dependency, every platform and filesystem, and the cost is
small for a source tree. A change is acted on once polling sees no further
change, so a checkout of many files is one restart. The stamp includes the
inode, so a file replaced by rename within the same clock tick is seen.

## Not done, and why

- OpenAPI generation: substantial, and not needed to serve requests. The
  `Dependant` and `Field` objects hold what it would need.
- Middleware for WebSocket routes: the `Middleware` signature returns a
  response, which a WebSocket does not have.
- Several worker processes or threads (`--workers`): every Soyokaze callback
  of a server reaches the one event loop that served it, so Python code runs
  on one thread whatever Soyokaze's worker count. Several processes would
  need `SO_REUSEPORT`, which is not available everywhere (see reloading).
- Reloading TLS certificates without a restart: `Serving.reload` exposes
  `soyokaze.Server.reload` for programs that want it; the command does not
  yet wire it to a signal.
