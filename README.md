# Akikaze

A FastAPI-like web framework built on [Soyokaze](https://github.com/nercone-dev/soyokaze).

```python
import dataclasses
from typing import Dict, Optional

from akikaze import Akikaze, HTTPException

app = Akikaze()

@dataclasses.dataclass
class Item:
    name: str
    price: float

items: Dict[int, Item] = {}

@app.get("/items/{item_id}")
async def read_item(item_id: int, q: Optional[str] = None) -> dict:
    if item_id not in items:
        raise HTTPException(404, "no such item")
    return {"item": items[item_id], "q": q}

@app.post("/items/{item_id}", status_code=201)
async def create_item(item_id: int, item: Item) -> Item:
    items[item_id] = item
    return item
```

```bash
akikaze main:app --port 8000 --reload
akikaze main:app -b tcp://[::]:443 -b quic://[::]:443 -b unix:/run/app.sock --certificate cert.pem --key key.pem
```

- Parameters are read from the path, query, headers, cookies, a JSON body or a
  form, and converted to their annotated types; a request that does not fit is
  answered `422` with every problem listed.
- Dependencies (`Depends`), including ones that `yield` for cleanup.
- Routers with prefixes, middleware, exception handlers, WebSocket routes and a
  lifespan.
- Any number of TCP, QUIC and Unix domain socket binds, on any addresses,
  served by one process or several (`--workers`).
- Forwarding fields believed from the proxies you name (`--forwarded-allow-ips`).
- `--reload` restarts on changes, keeping the old code serving until the new
  code listens where the platform allows.
- HTTP/1.1, HTTP/2 and HTTP/3, TLS and WebSocket come from Soyokaze.

Python 3.10 or newer. See [docs](docs/README.md).
