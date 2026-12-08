#!/usr/bin/env python3
"""Keep the upstream API key outside HBF task sandboxes.

The benchmark worker receives a short lived proxy token and talks to this
loopback Chat Completions endpoint. This process alone reads the upstream key.
It does not log request bodies, response bodies, or either credential.
"""

from __future__ import annotations

import argparse
import hmac
import json
import math
import socket
import stat
import sys
import threading
import time
from contextlib import suppress
from datetime import UTC
from email.utils import parsedate_to_datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

MAX_REQUEST_BYTES = 16 * 1024 * 1024
MAX_PACED_RETRIES = 5
MAX_RETRY_AFTER_SECONDS = 60
FALLBACK_CONNECT_TIMEOUT_SECONDS = 5


class RequestGate:
    """Reserve upstream request starts across every handler thread without bursts."""

    def __init__(self, requests_per_minute: int, *, clock=time.monotonic, sleeper=time.sleep):
        if type(requests_per_minute) is not int or requests_per_minute <= 0:
            raise ValueError("requests_per_minute must be a positive integer")
        self.interval = 60.0 / requests_per_minute
        self.clock = clock
        self.sleeper = sleeper
        self.lock = threading.Lock()
        self.next_start = float("-inf")

    def wait(self) -> float:
        while True:
            with self.lock:
                now = self.clock()
                if now >= self.next_start:
                    self.next_start = now + self.interval
                    return now
                delay = self.next_start - now
            self.sleeper(delay)


def retry_after_seconds(headers, *, now=time.time) -> float | None:
    """Return a bounded wait, infinity for an excessive wait, or None if absent."""
    value = headers.get("Retry-After")
    if not value:
        return None
    try:
        delay = float(value)
    except (TypeError, ValueError):
        try:
            date = parsedate_to_datetime(value)
        except (TypeError, ValueError, IndexError):
            return None
        if date.tzinfo is None:
            date = date.replace(tzinfo=UTC)
        delay = date.timestamp() - now()
    if not math.isfinite(delay):
        return None
    if delay > MAX_RETRY_AFTER_SECONDS:
        return math.inf
    return max(0.0, delay)


def read_secret(path: Path) -> str:
    info = path.lstat()
    if not stat.S_ISREG(info.st_mode) or info.st_mode & 0o077:
        raise ValueError(f"secret file must be a private regular file: {path}")
    value = path.read_text(encoding="utf-8").strip()
    if not value or "\n" in value or "\r" in value:
        raise ValueError(f"invalid secret file: {path}")
    return value


def transport_error_diagnostic(exc: BaseException) -> str:
    """Log only exception type names and numeric errno from the cause chain."""
    parts = []
    seen = set()
    while exc is not None and id(exc) not in seen and len(parts) < 8:
        seen.add(id(exc))
        part = type(exc).__name__
        errno = getattr(exc, "errno", None)
        if type(errno) is int:
            part += f"(errno={errno})"
        parts.append(part)
        exc = exc.__cause__
    return " <- ".join(parts)


def connect_bound_socket(
    host: str, port: int, *, interface: bytes, timeout: float | None,
    fallback_interface: bytes | None = None, local_address: str | None = None,
    socket_options=None, socket_module=socket,
):
    """Apply SO_BINDTODEVICE before connect; HTTPX applies socket_options too late."""
    addresses = socket_module.getaddrinfo(host, port, type=socket_module.SOCK_STREAM)
    last_error: OSError | None = None
    connect_timeout = timeout
    if fallback_interface is not None:
        connect_timeout = min(timeout, FALLBACK_CONNECT_TIMEOUT_SECONDS) if timeout is not None else FALLBACK_CONNECT_TIMEOUT_SECONDS
    interfaces = (interface,) if fallback_interface is None else (interface, fallback_interface)
    for selected_interface in interfaces:
        for family, sock_type, protocol, _name, address in addresses:
            sock = socket_module.socket(family, sock_type, protocol)
            try:
                sock.setsockopt(socket_module.SOL_SOCKET, socket_module.SO_BINDTODEVICE,
                                selected_interface)
                sock.settimeout(connect_timeout)
                if local_address is not None:
                    source = (local_address, 0, 0, 0) if family == socket_module.AF_INET6 else (local_address, 0)
                    sock.bind(source)
                for option in socket_options or ():
                    sock.setsockopt(*option)
                sock.connect(address)
                sock.setsockopt(socket_module.IPPROTO_TCP, socket_module.TCP_NODELAY, 1)
                return sock
            except OSError as exc:
                sock.close()
                last_error = exc
    if last_error is not None:
        raise last_error
    raise OSError("no TCP address available")


def make_bound_http_client(
    interface: str, *, timeout: float, fallback_interface: str | None = None,
):
    """Use a per-client network backend without changing host routes."""
    import httpcore
    import httpx
    from httpcore._backends.sync import SyncStream

    # HTTPX does not expose network_backend. Fail closed if its private pool
    # layout or the validated HTTPcore stream version changes.
    if (httpx.__version__, httpcore.__version__) != ("0.28.1", "1.0.9"):
        raise RuntimeError("outbound interface requires HTTPX 0.28.1 and HTTPcore 1.0.9")
    if not hasattr(socket, "SO_BINDTODEVICE"):
        raise RuntimeError("outbound interface binding requires Linux SO_BINDTODEVICE")
    def checked_interface(name: str) -> bytes:
        encoded = name.encode("utf-8")
        if not encoded or len(encoded) > 15 or b"\x00" in encoded:
            raise ValueError("invalid outbound interface name")
        try:
            socket.if_nametoindex(name)
        except OSError as exc:
            raise ValueError("outbound interface does not exist") from exc
        return encoded + b"\x00"

    encoded = checked_interface(interface)
    fallback_encoded = checked_interface(fallback_interface) if fallback_interface is not None else None
    if fallback_encoded == encoded:
        raise ValueError("fallback outbound interface must differ from primary")

    class BoundBackend(httpcore.SyncBackend):
        def connect_tcp(
            self, host, port, timeout=None, local_address=None, socket_options=None,
        ):
            try:
                sock = connect_bound_socket(
                    host, port, interface=encoded, fallback_interface=fallback_encoded,
                    timeout=timeout, local_address=local_address, socket_options=socket_options,
                )
            except TimeoutError as exc:
                raise httpcore.ConnectTimeout(str(exc)) from exc
            except OSError as exc:
                raise httpcore.ConnectError(str(exc)) from exc
            return SyncStream(sock)

    transport_options = {"retries": 0, "trust_env": False}
    if fallback_encoded is not None:
        # A reused connection might outlive the route that established it.
        transport_options["limits"] = httpx.Limits(max_keepalive_connections=0)
    transport = httpx.HTTPTransport(**transport_options)
    pool = getattr(transport, "_pool", None)
    if pool is None or not hasattr(pool, "_network_backend"):
        transport.close()
        raise RuntimeError("HTTPX transport does not support a custom network backend")
    pool._network_backend = BoundBackend()
    return httpx.Client(transport=transport, trust_env=False, timeout=timeout)


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, *_args: object) -> None:
        pass

    def reply(self, status: int, body: bytes, content_type: str = "application/json") -> None:
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Connection", "close")
        self.end_headers()
        self.close_connection = True
        with suppress(BrokenPipeError, ConnectionResetError):
            self.wfile.write(body)

    def do_POST(self) -> None:  # noqa: N802
        if self.path != "/v1/chat/completions":
            self.reply(404, b'{"error":{"message":"unknown endpoint"}}')
            return
        supplied = self.headers.get("Authorization", "")
        expected = "Bearer " + self.server.proxy_token
        if not hmac.compare_digest(supplied, expected):
            self.reply(401, b'{"error":{"message":"invalid proxy token"}}')
            return
        try:
            size = int(self.headers.get("Content-Length", ""))
            if self.headers.get("Transfer-Encoding") or not 0 < size <= MAX_REQUEST_BYTES:
                raise ValueError("invalid request size")
            body = self.rfile.read(size)
            payload = json.loads(body)
            if not isinstance(payload, dict) or payload.get("stream") is not False:
                raise ValueError("non-streaming Chat Completions JSON required")
        except (ValueError, TypeError):
            self.reply(400, b'{"error":{"message":"invalid Chat Completions request"}}')
            return
        for retry in range(MAX_PACED_RETRIES + 1 if self.server.request_gate else 1):
            if self.server.request_gate:
                self.server.request_gate.wait()
            try:
                response = self.server.upstream_client.post(
                    "/chat/completions", cast_to=self.server.response_type, body=payload,
                )
            except self.server.api_status_error as exc:
                headers = exc.response.headers
                if (self.server.request_gate and exc.status_code == 429
                        and retry < MAX_PACED_RETRIES
                        and headers.get("x-should-retry") != "false"):
                    delay = retry_after_seconds(headers)
                    if delay != math.inf:
                        self.server.retry_sleeper(delay if delay is not None else min(3 * 2**retry, 30))
                        continue
                self.reply(exc.status_code, exc.response.content,
                           headers.get("Content-Type", "application/json"))
                return
            except self.server.transport_errors as exc:
                print("proxy upstream transport:", transport_error_diagnostic(exc),
                      file=sys.stderr, flush=True)
                self.reply(502, b'{"error":{"message":"upstream connection failed"}}')
                return
            self.reply(response.status_code, response.content,
                       response.headers.get("Content-Type", "application/json"))
            return


def make_server(
    upstream: str, *, key_file: Path, token_file: Path, port: int, timeout: float = 600,
    requests_per_minute: int | None = None,
    outbound_interface: str | None = None,
    fallback_outbound_interface: str | None = None,
) -> ThreadingHTTPServer:
    if not upstream.startswith("https://") or not upstream.endswith("/v1"):
        raise ValueError("upstream must be an HTTPS /v1 base URL")
    if timeout <= 0:
        raise ValueError("timeout must be positive")
    if requests_per_minute is not None and (type(requests_per_minute) is not int or requests_per_minute <= 0):
        raise ValueError("requests_per_minute must be a positive integer")
    if fallback_outbound_interface is not None and outbound_interface is None:
        raise ValueError("fallback outbound interface requires a primary outbound interface")
    import httpx
    from openai import APIConnectionError, APIStatusError, APITimeoutError, OpenAI

    upstream_key = read_secret(key_file)
    proxy_token = read_secret(token_file)
    client_options = {
        "api_key": upstream_key, "base_url": upstream, "timeout": timeout,
        "max_retries": 0 if requests_per_minute else 5,
    }
    http_client = None
    if outbound_interface is not None:
        http_client = make_bound_http_client(
            outbound_interface, timeout=timeout,
            fallback_interface=fallback_outbound_interface,
        )
        client_options["http_client"] = http_client
    try:
        client = OpenAI(**client_options)
    except Exception:
        if http_client is not None:
            http_client.close()
        raise
    try:
        server = ThreadingHTTPServer(("127.0.0.1", port), Handler)
    except Exception:
        client.close()
        raise
    server.upstream_client = client
    server.proxy_token = proxy_token
    server.response_type = httpx.Response
    server.api_status_error = APIStatusError
    server.transport_errors = (APIConnectionError, APITimeoutError)
    server.request_gate = RequestGate(requests_per_minute) if requests_per_minute else None
    server.retry_sleeper = time.sleep
    return server


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--upstream", required=True)
    parser.add_argument("--key-file", type=Path, required=True)
    parser.add_argument("--token-file", type=Path, required=True)
    parser.add_argument("--port", type=int, required=True)
    parser.add_argument("--timeout", type=float, default=600)
    parser.add_argument("--requests-per-minute", type=int,
                        help="Shared upstream rate cap for all worker threads; no burst")
    parser.add_argument("--outbound-interface",
                        help="Bind outbound upstream TCP sockets to this Linux interface")
    parser.add_argument("--fallback-outbound-interface",
                        help="Try this interface after a primary TCP connection failure")
    args = parser.parse_args()
    server = make_server(args.upstream, key_file=args.key_file, token_file=args.token_file,
                         port=args.port, timeout=args.timeout,
                         requests_per_minute=args.requests_per_minute,
                         outbound_interface=args.outbound_interface,
                         fallback_outbound_interface=args.fallback_outbound_interface)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
        server.upstream_client.close()


if __name__ == "__main__":
    main()
