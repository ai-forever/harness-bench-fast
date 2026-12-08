"""The task worker must never receive the upstream credential."""

from __future__ import annotations

import importlib.util
import json
import threading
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
    status = 200
    headers = {"Content-Type": "application/json"}

    def __init__(self, body: bytes):
        self.body = body

    def read(self) -> bytes:
        return self.body

    def __enter__(self):
        return self

    def __exit__(self, *_args):
        return None


class _Opener:
    def __init__(self):
        self.requests = []

    def open(self, request, timeout):
        self.requests.append((request, timeout))
        return _Response(b'{"model":"test-build","choices":[{"message":{"content":"ok"}}]}')


@contextmanager
def _proxy():
    module = _module()
    server = module.ThreadingHTTPServer(("127.0.0.1", 0), module.Handler)
    server.upstream = "https://example.invalid/v1"
    server.upstream_key = "upstream-secret"
    server.proxy_token = "temporary-token"
    server.upstream_timeout = 7
    server.opener = _Opener()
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
        assert len(server.opener.requests) == 1
        upstream, timeout = server.opener.requests[0]
        assert upstream.full_url == "https://example.invalid/v1/chat/completions"
        assert upstream.get_header("Authorization") == "Bearer upstream-secret"
        assert json.loads(upstream.data) == payload
        assert timeout == 7


def test_proxy_rejects_bad_token_and_stream_without_upstream_call():
    payload = {"model": "model", "messages": [], "stream": False}
    with _proxy() as server:
        assert _send(server, "bad", payload)[0] == 401
        assert _send(server, "temporary-token", {**payload, "stream": True})[0] == 400
        assert server.opener.requests == []
