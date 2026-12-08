"""The task worker must never receive the upstream credential."""

from __future__ import annotations

import importlib.util
import json
import sys
import threading
import types
from contextlib import contextmanager
from pathlib import Path
from urllib.error import HTTPError
from urllib.request import Request, urlopen


def _module():
    script = Path(__file__).resolve().parents[1] / "scripts/hbf_freehand_proxy.py"
    spec = importlib.util.spec_from_file_location("hbf_freehand_proxy", script)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class _Response:
    def __init__(self, body: bytes, status: int = 200, content_type: str = "application/json"):
        self.content = body
        self.status_code = status
        self.headers = {"Content-Type": content_type}


class _StatusError(Exception):
    def __init__(self, status: int, body: bytes):
        self.status_code = status
        self.response = _Response(body, status)


class _ConnectionError(Exception):
    pass


class _Client:
    def __init__(self):
        self.requests = []
        self.failure = None

    def post(self, path, *, cast_to, body):
        self.requests.append((path, cast_to, body))
        if self.failure:
            raise self.failure
        return _Response(b'{"model":"test-build","choices":[{"message":{"content":"ok"}}]}')

    def close(self):
        pass


@contextmanager
def _proxy():
    module = _module()
    server = module.ThreadingHTTPServer(("127.0.0.1", 0), module.Handler)
    server.upstream_client = _Client()
    server.proxy_token = "temporary-token"
    server.response_type = _Response
    server.api_status_error = _StatusError
    server.transport_errors = (_ConnectionError,)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield server
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=2)


def _send(server, token: str, payload: dict) -> tuple[int, bytes]:
    request = Request(
        f"http://127.0.0.1:{server.server_port}/v1/chat/completions",
        data=json.dumps(payload).encode(),
        headers={"Authorization": f"Bearer {token}", "Content-Type": "application/json"},
        method="POST",
    )
    try:
        with urlopen(request, timeout=2) as response:
            return response.status, response.read()
    except HTTPError as exc:
        return exc.code, exc.read()


def test_proxy_replaces_only_credential_and_preserves_chat_body():
    payload = {"model": "model", "messages": [{"role": "user", "content": "hi"}],
               "stream": False, "provider": {"sort": "price"}}
    with _proxy() as server:
        status, response = _send(server, "temporary-token", payload)
        assert status == 200
        assert json.loads(response)["model"] == "test-build"
        assert server.upstream_client.requests == [
            ("/chat/completions", _Response, payload),
        ]


def test_proxy_rejects_bad_token_and_stream_without_upstream_call():
    payload = {"model": "model", "messages": [], "stream": False}
    with _proxy() as server:
        assert _send(server, "bad", payload)[0] == 401
        assert _send(server, "temporary-token", {**payload, "stream": True})[0] == 400
        assert server.upstream_client.requests == []


def test_proxy_preserves_upstream_error_status_and_body():
    payload = {"model": "model", "messages": [], "stream": False}
    with _proxy() as server:
        server.upstream_client.failure = _StatusError(429, b'{"error":"overloaded"}')
        assert _send(server, "temporary-token", payload) == (429, b'{"error":"overloaded"}')
        server.upstream_client.failure = _ConnectionError()
        status, body = _send(server, "temporary-token", payload)
        assert status == 502
        assert b"upstream connection failed" in body
        assert b"temporary-token" not in body


def test_make_server_uses_sdk_with_inflight_retries(tmp_path: Path, monkeypatch):
    module = _module()
    created = []
    sdk = types.ModuleType("openai")

    def make_client(**kwargs):
        created.append(kwargs)
        return _Client()

    sdk.OpenAI = make_client
    sdk.APIStatusError = _StatusError
    sdk.APIConnectionError = _ConnectionError
    sdk.APITimeoutError = _ConnectionError
    httpx = types.ModuleType("httpx")
    httpx.Response = _Response
    monkeypatch.setitem(sys.modules, "openai", sdk)
    monkeypatch.setitem(sys.modules, "httpx", httpx)
    key_file, token_file = tmp_path / "key", tmp_path / "token"
    key_file.write_text("provider-secret")
    token_file.write_text("temporary-token")
    key_file.chmod(0o600)
    token_file.chmod(0o600)
    server = module.make_server("https://example.invalid/v1", key_file=key_file,
                                token_file=token_file, port=0, timeout=7)
    try:
        assert created == [{
            "api_key": "provider-secret", "base_url": "https://example.invalid/v1",
            "timeout": 7, "max_retries": 5,
        }]
        assert server.response_type is _Response
        assert server.proxy_token == "temporary-token"
    finally:
        server.upstream_client.close()
        server.server_close()
