"""The task worker must never receive the upstream credential."""

from __future__ import annotations

import importlib.util
import json
import sys
import threading
import types
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta
from email.utils import format_datetime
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
    def __init__(self, status: int, body: bytes, headers: dict | None = None):
        self.status_code = status
        self.response = _Response(body, status)
        self.response.headers.update(headers or {})


class _ConnectionError(Exception):
    pass


class _Client:
    def __init__(self):
        self.requests = []
        self.failure = None
        self.outcomes = []
        self.clock = None
        self.starts = []

    def post(self, path, *, cast_to, body):
        self.requests.append((path, cast_to, body))
        if self.clock:
            self.starts.append(self.clock())
        if self.outcomes:
            outcome = self.outcomes.pop(0)
            if isinstance(outcome, Exception):
                raise outcome
            return outcome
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
    server.request_gate = None
    server.retry_sleeper = None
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


def test_proxy_preserves_upstream_error_status_and_body(capsys):
    payload = {"model": "model", "messages": [], "stream": False}
    with _proxy() as server:
        server.upstream_client.failure = _StatusError(429, b'{"error":"overloaded"}')
        assert _send(server, "temporary-token", payload) == (429, b'{"error":"overloaded"}')
        cause = OSError(113, "provider-secret")
        failure = _ConnectionError("temporary-token")
        failure.__cause__ = cause
        server.upstream_client.failure = failure
        status, body = _send(server, "temporary-token", payload)
        assert status == 502
        assert b"upstream connection failed" in body
        assert b"temporary-token" not in body
    diagnostic = capsys.readouterr().err
    assert "_ConnectionError <- OSError(errno=113)" in diagnostic
    assert "provider-secret" not in diagnostic
    assert "temporary-token" not in diagnostic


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

    paced = module.make_server("https://example.invalid/v1", key_file=key_file,
                               token_file=token_file, port=0, timeout=7,
                               requests_per_minute=20)
    try:
        assert created[-1]["max_retries"] == 0
        assert paced.request_gate.interval == 3
    finally:
        paced.upstream_client.close()
        paced.server_close()

    bound_http_client = _Client()
    bound_options = []

    def make_bound_client(interface, *, timeout, fallback_interface=None):
        bound_options.append((interface, fallback_interface, timeout))
        return bound_http_client

    monkeypatch.setattr(module, "make_bound_http_client", make_bound_client)
    bound = module.make_server("https://example.invalid/v1", key_file=key_file,
                               token_file=token_file, port=0, timeout=7,
                               requests_per_minute=20, outbound_interface="test0",
                               fallback_outbound_interface="test1")
    try:
        assert created[-1]["http_client"] is bound_http_client
        assert created[-1]["max_retries"] == 0
        assert bound_options == [("test0", "test1", 7)]
    finally:
        bound.upstream_client.close()
        bound.server_close()


def test_bound_socket_sets_device_before_connect_and_closes_on_error():
    module = _module()
    events = []

    class FakeSocket:
        def setsockopt(self, *args):
            events.append(("setsockopt", args))

        def settimeout(self, value):
            events.append(("timeout", value))

        def connect(self, address):
            events.append(("connect", address))

        def close(self):
            events.append(("close",))

    class FakeSocketModule:
        SOCK_STREAM = 1
        AF_INET6 = 10
        SOL_SOCKET = 1
        SO_BINDTODEVICE = 25
        IPPROTO_TCP = 6
        TCP_NODELAY = 1

        @staticmethod
        def getaddrinfo(host, port, *, type):
            assert (host, port, type) == ("example.invalid", 443, 1)
            return [(2, 1, 6, "", ("192.0.2.1", 443))]

        @staticmethod
        def socket(*_args):
            return FakeSocket()

    fake = FakeSocketModule()
    sock = module.connect_bound_socket("example.invalid", 443, interface=b"test0\0",
                                       timeout=4, socket_module=fake)
    assert isinstance(sock, FakeSocket)
    assert events[0] == ("setsockopt", (fake.SOL_SOCKET, fake.SO_BINDTODEVICE, b"test0\0"))
    assert events.index(("connect", ("192.0.2.1", 443))) > 0
    assert events[-1] == ("setsockopt", (fake.IPPROTO_TCP, fake.TCP_NODELAY, 1))

    events.clear()

    def failed_connect(self, address):
        events.append(("connect", address))
        raise OSError("network down")

    FakeSocket.connect = failed_connect
    try:
        module.connect_bound_socket("example.invalid", 443, interface=b"test0\0",
                                    timeout=4, socket_module=fake)
    except OSError as exc:
        assert str(exc) == "network down"
    else:
        raise AssertionError("connection failure must surface")
    assert events[-1] == ("close",)


def test_bound_socket_falls_back_after_timeout_and_caps_each_connect():
    module = _module()
    events = []

    class FakeSocket:
        def __init__(self):
            self.interface = None

        def setsockopt(self, _level, option, value):
            if option == 25:
                self.interface = value
                events.append(("bind-device", value))

        def settimeout(self, value):
            events.append(("timeout", self.interface, value))

        def connect(self, _address):
            events.append(("connect", self.interface))
            if self.interface == b"primary\0":
                raise TimeoutError("secret first route failure")

        def close(self):
            events.append(("close", self.interface))

    class FakeSocketModule:
        SOCK_STREAM = 1
        AF_INET6 = 10
        SOL_SOCKET = 1
        SO_BINDTODEVICE = 25
        IPPROTO_TCP = 6
        TCP_NODELAY = 1

        @staticmethod
        def getaddrinfo(_host, _port, *, type):
            assert type == 1
            return [(2, 1, 6, "", ("192.0.2.1", 443))]

        @staticmethod
        def socket(*_args):
            return FakeSocket()

    fake = FakeSocketModule()
    sock = module.connect_bound_socket(
        "example.invalid", 443, interface=b"primary\0",
        fallback_interface=b"backup\0", timeout=600, socket_module=fake,
    )
    assert sock.interface == b"backup\0"
    assert events[:4] == [
        ("bind-device", b"primary\0"),
        ("timeout", b"primary\0", 5),
        ("connect", b"primary\0"),
        ("close", b"primary\0"),
    ]
    assert events[4:7] == [
        ("bind-device", b"backup\0"),
        ("timeout", b"backup\0", 5),
        ("connect", b"backup\0"),
    ]

    events.clear()

    def both_fail(self, _address):
        events.append(("connect", self.interface))
        raise TimeoutError("secret both routes failed")

    FakeSocket.connect = both_fail
    try:
        module.connect_bound_socket(
            "example.invalid", 443, interface=b"primary\0",
            fallback_interface=b"backup\0", timeout=600, socket_module=fake,
        )
    except TimeoutError:
        pass
    else:
        raise AssertionError("both failed routes must surface a transport error")
    assert [item for item in events if item[0] == "close"] == [
        ("close", b"primary\0"), ("close", b"backup\0"),
    ]


class _FakeClock:
    def __init__(self):
        self.value = 0.0
        self.lock = threading.Lock()

    def now(self) -> float:
        with self.lock:
            return self.value

    def sleep(self, seconds: float) -> None:
        with self.lock:
            self.value += seconds


def test_request_gate_spaces_handler_threads_without_burst():
    module = _module()
    clock = _FakeClock()
    gate = module.RequestGate(20, clock=clock.now, sleeper=clock.sleep)
    with ThreadPoolExecutor(max_workers=8) as pool:
        starts = list(pool.map(lambda _: gate.wait(), range(8)))
    assert sorted(starts) == [float(3 * index) for index in range(8)]


def test_paced_429_retry_honors_retry_after_and_preserves_final_body():
    module = _module()
    clock = _FakeClock()
    payload = {"model": "model", "messages": [], "stream": False}
    with _proxy() as server:
        server.request_gate = module.RequestGate(20, clock=clock.now, sleeper=clock.sleep)
        server.retry_sleeper = clock.sleep
        server.upstream_client.clock = clock.now
        server.upstream_client.outcomes = [
            _StatusError(429, b'{"error":"limited"}', {"Retry-After": "5"}),
            _Response(b'{"model":"test-build","choices":[]}'),
        ]
        assert _send(server, "temporary-token", payload) == (
            200, b'{"model":"test-build","choices":[]}',
        )
        assert server.upstream_client.starts == [0.0, 5.0]


def test_retry_after_date_is_bounded():
    module = _module()
    now = datetime(2026, 12, 8, tzinfo=UTC)
    soon = format_datetime(now + timedelta(seconds=7))
    late = format_datetime(now + timedelta(seconds=61))
    assert module.retry_after_seconds({"Retry-After": soon}, now=now.timestamp) == 7
    assert module.retry_after_seconds({"Retry-After": late}, now=now.timestamp) == float("inf")


def test_paced_429_with_excessive_retry_after_preserves_error_without_sleep():
    module = _module()
    clock = _FakeClock()
    payload = {"model": "model", "messages": [], "stream": False}
    with _proxy() as server:
        server.request_gate = module.RequestGate(20, clock=clock.now, sleeper=clock.sleep)
        server.retry_sleeper = clock.sleep
        server.upstream_client.outcomes = [
            _StatusError(429, b'{"error":"limited"}', {"Retry-After": "120"}),
        ]
        assert _send(server, "temporary-token", payload) == (429, b'{"error":"limited"}')
        assert len(server.upstream_client.requests) == 1
        assert clock.now() == 0
