"""仅替换模型请求的网络传输，保留 SDK 的请求构造和错误处理。"""

from functools import partial

import httpx

from backend.llm import transport


def mock_http(monkeypatch, handler):
    factory = partial(httpx.Client, transport=httpx.MockTransport(handler))
    monkeypatch.setattr(transport, "HTTPClient", factory)
