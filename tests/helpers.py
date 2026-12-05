import asyncio
import json
from typing import Any, Mapping, Optional, Tuple, Union

import soyokaze

from akikaze import Akikaze

class Call:
    """Answers one request with an application, in process, without a server."""

    @classmethod
    def run(cls, app: Akikaze, method: str, target: str, *, headers: Optional[Mapping[str, str]] = None, body: Optional[Union[str, bytes]] = None) -> Tuple[soyokaze.Response, bytes]:
        async def answer() -> Tuple[soyokaze.Response, bytes]:
            response = await app.on_request(soyokaze.Request(method, target, headers=headers, body=body))
            return response, await response.bytes()
        return asyncio.run(answer())

    @classmethod
    def json(cls, app: Akikaze, method: str, target: str, *, headers: Optional[Mapping[str, str]] = None, body: Optional[Any] = None) -> Tuple[int, Any]:
        # Any: the JSON the application answered with, and the body to send.
        sent_headers = dict(headers or {})
        sent: Optional[str] = None
        if body is not None:
            sent = body if isinstance(body, str) else json.dumps(body)
            sent_headers.setdefault("content-type", "application/json")
        response, data = cls.run(app, method, target, headers=sent_headers, body=sent)
        return response.status_code, (json.loads(data) if data else None)
