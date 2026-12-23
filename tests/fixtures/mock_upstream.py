"""Mock SSE upstream servers for Fleet Gateway E2E tests.

Each server is a minimal asyncio HTTP server speaking the OpenAI Chat
Completions streaming contract. Tests configure the response body and
status per scenario.
"""

from __future__ import annotations

import asyncio
import json
import threading
from dataclasses import dataclass, field


@dataclass
class RequestRecord:
    method: str
    path: str
    headers: dict[str, str]
    body: bytes | None


@dataclass
class MockUpstream:
    """A minimal loopback HTTP server that records every request.

    `sse_payload` is the raw bytes returned for a streaming chat
    completion. `status` is the HTTP status. `models_payload` is the
    JSON returned for GET /v1/models. `health_ok` controls GET /health.
    """

    host: str = "127.0.0.1"
    port: int = 0
    sse_payload: bytes = b"data: {\"choices\":[]}\n\ndata: [DONE]\n\n"
    status: int = 200
    models_payload: str = '{"object":"list","data":[]}'
    health_ok: bool = True
    json_chat: str | None = None
    connect_refused: bool = False
    records: list[RequestRecord] = field(default_factory=list)

    _loop: asyncio.AbstractEventLoop | None = None
    _server: asyncio.AbstractServer | None = None
    _thread: threading.Thread | None = None

    def start(self) -> int:
        """Bind and serve on a background thread; return the port."""
        if self.connect_refused:
            return self.port
        self._loop = asyncio.new_event_loop()

        def _run() -> None:
            assert self._loop is not None
            asyncio.set_event_loop(self._loop)
            self._loop.run_until_complete(self._amain())

        self._thread = threading.Thread(target=_run, daemon=True)
        self._thread.start()
        # Wait until the port is bound.
        while self.port == 0:
            if self._server is not None:
                sockets = self._server.sockets
                if sockets:
                    self.port = sockets[0].getsockname()[1]
            if not self._thread.is_alive():
                raise RuntimeError("mock upstream thread died during startup")
            threading.Event().wait(0.01)
        return self.port

    async def _amain(self) -> None:
        assert self._loop is not None
        self._server = await asyncio.start_server(self._handle, self.host, 0)
        sockets = self._server.sockets
        if sockets:
            self.port = sockets[0].getsockname()[1]
        async with self._server:
            await self._server.serve_forever()

    def stop(self) -> None:
        if self._loop is not None and self._server is not None:
            self._loop.call_soon_threadsafe(self._server.close)
        if self._thread is not None:
            self._thread.join(timeout=5)
            self._thread = None
        if self._loop is not None and not self._loop.is_closed():
            self._loop.call_soon_threadsafe(self._loop.stop)
            self._loop.close()
            self._loop = None
        self._server = None

    async def _handle(
        self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter
    ) -> None:
        try:
            request_line = await reader.readline()
            if not request_line:
                return
            parts = request_line.decode(errors="replace").split(" ")
            method = parts[0]
            path = parts[1] if len(parts) > 1 else "/"
            headers: dict[str, str] = {}
            while True:
                line = await reader.readline()
                if line in (b"\r\n", b"", None):
                    break
                decoded = line.decode(errors="replace").rstrip("\r\n")
                if ": " in decoded:
                    k, v = decoded.split(": ", 1)
                    headers[k.lower()] = v
            content_length = int(headers.get("content-length", "0"))
            body = await reader.readexactly(content_length) if content_length else b""

            self.records.append(RequestRecord(method, path, headers, body))

            if path == "/health":
                body_out = b"ok\n" if self.health_ok else b"fail\n"
                status = 200 if self.health_ok else 503
                writer.write(
                    f"HTTP/1.1 {status} OK\r\nContent-Length: {len(body_out)}\r\n\r\n".encode()
                    + body_out
                )
            elif path == "/v1/models":
                body_out = self.models_payload.encode()
                writer.write(
                    f"HTTP/1.1 200 OK\r\nContent-Type: application/json\r\nContent-Length: {len(body_out)}\r\n\r\n".encode()
                    + body_out
                )
            elif path == "/v1/chat/completions" and self.json_chat is not None:
                body_out = self.json_chat.encode()
                writer.write(
                    f"HTTP/1.1 200 OK\r\nContent-Type: application/json\r\nContent-Length: {len(body_out)}\r\n\r\n".encode()
                    + body_out
                )
            elif path == "/v1/chat/completions":
                writer.write(
                    f"HTTP/1.1 {self.status} OK\r\nContent-Type: text/event-stream\r\nCache-Control: no-cache\r\nConnection: keep-alive\r\n\r\n".encode()
                    + self.sse_payload
                )
            else:
                writer.write(b"HTTP/1.1 404 Not Found\r\nContent-Length: 0\r\n\r\n")
            await writer.drain()
        except (asyncio.IncompleteReadError, ConnectionResetError, BrokenPipeError):
            pass
        finally:
            try:
                writer.close()
                await writer.wait_closed()
            except Exception:
                pass


def sse_tool_call(
    calls: list[dict] | None = None,
    content: str | None = None,
    finish: str | None = "stop",
) -> bytes:
    """Build a minimal SSE streaming payload."""
    parts: list[str] = []
    if calls:
        parts.append(
            'data: {"choices": [{"delta": {"tool_calls": '
            + json.dumps(calls)
            + "}}]}\n\n"
        )
    if content is not None:
        parts.append(
            'data: {"choices": [{"delta": {"content": '
            + json.dumps(content)
            + "}}]}\n\n"
        )
    if finish:
        parts.append(
            'data: {"choices": [{"delta": {}, "finish_reason": '
            + json.dumps(finish)
            + "}}]}\n\n"
        )
    parts.append("data: [DONE]\n\n")
    return "".join(parts).encode()


def sse_text(text: str, finish: str = "stop") -> bytes:
    return sse_tool_call(None, text, finish)
