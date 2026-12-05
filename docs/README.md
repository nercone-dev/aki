# Akikaze

Akikaze is a web framework in the style of FastAPI. An application is a
`soyokaze.Handler`, so everything Soyokaze serves (HTTP/1.1, HTTP/2, HTTP/3,
TLS, WebSocket) is available, and an application can be handed to
`soyokaze.Server` directly.

- [Guide](guide.md): routes, parameters, bodies, dependencies, responses,
  errors, middleware, WebSocket, serving.
- [Coming from FastAPI](fastapi.md): what is the same and what differs.

```bash
uv add akikaze
```
