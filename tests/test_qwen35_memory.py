"""qwen3.5 memory injection does not touch other models."""

import asyncio

from fleet_gateway.qwen35_memory import inject_qwen35_memory, insert_memory


def test_insert_memory_after_existing_system_messages():
    messages = [
        {"role": "system", "content": "stay"},
        {"role": "user", "content": "question"},
    ]
    updated = insert_memory(messages, ["fact one"])
    assert updated[0]["content"] == "stay"
    assert "<memory>" in updated[1]["content"]
    assert "fact one" in updated[1]["content"]
    assert updated[2]["role"] == "user"


def test_other_models_are_not_retrieved(monkeypatch):
    called = False

    class Boom:
        async def __aenter__(self):
            nonlocal called
            called = True
            return self

        async def __aexit__(self, *args):
            return None

        async def post(self, *args, **kwargs):
            raise AssertionError("retrieve must not run")

    monkeypatch.setattr(
        "fleet_gateway.qwen35_memory.httpx.AsyncClient", lambda **kwargs: Boom()
    )
    messages = [{"role": "user", "content": "hello"}]
    result = asyncio.run(inject_qwen35_memory("qwen4-35b-a3b-ud-q4_k_xl", messages))
    assert result.messages is messages
    assert result.query == ""
    assert result.chunks == []
    assert result.inserted is False
    assert called is False


def test_two_chunks_insert_in_order(monkeypatch):
    class Client:
        def __init__(self, **kwargs):
            return None

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return None

        async def post(self, url, json=None):
            class Response:
                status_code = 200

                def json(self):
                    return {"chunks": [{"text": "one"}, {"text": "two"}]}

            return Response()

    monkeypatch.setattr("fleet_gateway.qwen35_memory.httpx.AsyncClient", Client)
    result = asyncio.run(
        inject_qwen35_memory("qwen3.5-9b-exp", [{"role": "user", "content": "where"}])
    )
    assert result.query == "where"
    assert result.chunks == ["one", "two"]
    assert result.inserted is True
    body = result.messages[0]["content"]
    assert "<memory>" in body
    assert body.index("one") < body.index("two")


def test_retrieve_sends_admin_header_not_authorization(monkeypatch):
    seen: dict[str, object] = {}

    class Client:
        def __init__(self, **kwargs):
            return None

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return None

        async def post(self, url, json=None, headers=None):
            seen["url"] = url
            seen["headers"] = headers

            class Response:
                status_code = 200

                def json(self):
                    return {"chunks": []}

            return Response()

    monkeypatch.setenv("ECHO_ADMIN_TOKEN", "admin-token")
    monkeypatch.delenv("ECHO_PERSISTENT_TOKEN", raising=False)
    monkeypatch.setattr("fleet_gateway.qwen35_memory.httpx.AsyncClient", Client)
    asyncio.run(inject_qwen35_memory("qwen3.5-9b-exp", [{"role": "user", "content": "where"}]))
    assert seen["headers"] == {"X-Echo-Admin-Token": "admin-token"}
    assert str(seen["url"]).endswith("/v1/retrieve")


def test_timeout_does_not_insert(monkeypatch):
    import httpx

    class Client:
        def __init__(self, **kwargs):
            return None

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return None

        async def post(self, *args, **kwargs):
            raise httpx.TimeoutException("slow")

    monkeypatch.setattr("fleet_gateway.qwen35_memory.httpx.AsyncClient", Client)
    messages = [{"role": "user", "content": "where"}]
    result = asyncio.run(inject_qwen35_memory("qwen3.5-9b-exp", messages))
    assert result.chunks == []
    assert result.inserted is False
    assert result.messages == messages
    assert all(
        "<memory>" not in str(message.get("content")) for message in result.messages
    )


def test_timeout_returns_retrieve_failed(monkeypatch):
    import httpx

    class Client:
        def __init__(self, **kwargs):
            return None

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return None

        async def post(self, *args, **kwargs):
            raise httpx.TimeoutException("slow")

    monkeypatch.setattr("fleet_gateway.qwen35_memory.httpx.AsyncClient", Client)
    messages = [{"role": "user", "content": "where"}]
    original = list(messages)
    result = asyncio.run(inject_qwen35_memory("qwen3.5-9b-exp", messages))
    assert result.error == "retrieve_failed"
    assert result.inserted is False
    assert result.messages == original
