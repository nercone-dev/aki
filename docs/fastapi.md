# Coming from FastAPI

Most FastAPI code reads the same in Akikaze: `app.get(...)`, path and query
parameters from the signature, `Path`/`Query`/`Header`/`Cookie`/`Body`/`Form`,
`Depends` (with `yield`), `HTTPException`, `exception_handler`, routers with
`include_router`, `lifespan`, and the `{"detail": [...]}` shape of a `422`.

What differs:

| FastAPI | Akikaze | Why |
|---|---|---|
| Pydantic models | Dataclasses, converted by `Converter` | No dependency beyond Soyokaze. |
| `APIRouter` | `Router` | |
| `uvicorn main:app` | `akikaze main:app` | Soyokaze is the server. |
| `--uds`, `--reload`, `--workers` | The same, and `--bind` for any number of TCP, QUIC and Unix socket binds | |
| `--forwarded-allow-ips` (uvicorn trusts `127.0.0.1` by default) | The same, trusting nobody by default; `request.remote()` is the client | A server should not believe forwarding fields it was not told to. |
| `--no-server-header` (`server_header=False`) | The same | Leaves out `Server: Soyokaze`; a `Server` the application sets is kept. |
| `request.client` | `request.remote()` (or `request.client`, the peer as text) | |
| `--fd` | `--fd tcp:3` names the kind of socket | Checked rather than guessed. |
| `uvicorn.run(app, host=..., port=...)` | `app.run("tcp://HOST:PORT", ...)` | One form for every kind of bind. |
| `--host localhost` | An IP address: `127.0.0.1` or `::1` | Soyokaze does not resolve names. |
| First route added wins | Routes without parameters win, then the rest in order | `/users/me` works whatever the order. |
| `methods=["get"]` works | `ValueError`: write `"GET"` | Methods are case-sensitive (RFC 9110 §9.1). |
| `{name}.txt`, `{id:int}` in templates | A parameter takes a whole segment; only `:path` | Types come from annotations. |
| `/items/` redirects to `/items` | They are different paths | Nothing happens that was not asked for. |
| A wrong `Content-Type` on a JSON body is `422` | `415` | RFC 9110 §15.5.16. |
| `Union[int, str]` keeps `"5"` as text | Members are tried left to right: `5` | Predictable without Pydantic's "smart" rules. |
| `WebSocketException(4001)` | Only `soyokaze.CloseCode` codes | Soyokaze's Python binding sends only those. |
| `request.state`, `app.state` | `request.scope` (a dict), attributes on the app | |
| `Response` parameter to set headers | Return a `soyokaze.Response` | |

Not provided: OpenAPI and the documentation pages, `BackgroundTasks`,
`response_model` filtering, `TestClient` (call `await app.on_request(soyokaze.Request(...))`
for a request in process, or serve on `Port.TCP(0)` and use `soyokaze.Client`).
