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
import stat
from contextlib import suppress
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

MAX_REQUEST_BYTES = 16 * 1024 * 1024


def read_secret(path: Path) -> str:
    info = path.lstat()
    if not stat.S_ISREG(info.st_mode) or info.st_mode & 0o077:
        raise ValueError(f"secret file must be a private regular file: {path}")
    value = path.read_text(encoding="utf-8").strip()
    if not value or "\n" in value or "\r" in value:
        raise ValueError(f"invalid secret file: {path}")
    return value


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
        try:
            response = self.server.upstream_client.post(
                "/chat/completions", cast_to=self.server.response_type, body=payload,
            )
            self.reply(response.status_code, response.content,
                       response.headers.get("Content-Type", "application/json"))
        except self.server.api_status_error as exc:
            self.reply(exc.status_code, exc.response.content,
                       exc.response.headers.get("Content-Type", "application/json"))
        except self.server.transport_errors:
            self.reply(502, b'{"error":{"message":"upstream connection failed"}}')


def make_server(
    upstream: str, *, key_file: Path, token_file: Path, port: int, timeout: float = 600,
) -> ThreadingHTTPServer:
    if not upstream.startswith("https://") or not upstream.endswith("/v1"):
        raise ValueError("upstream must be an HTTPS /v1 base URL")
    if timeout <= 0:
        raise ValueError("timeout must be positive")
    import httpx
    from openai import APIConnectionError, APIStatusError, APITimeoutError, OpenAI

    upstream_key = read_secret(key_file)
    proxy_token = read_secret(token_file)
    client = OpenAI(api_key=upstream_key, base_url=upstream, timeout=timeout, max_retries=5)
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
    return server


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--upstream", required=True)
    parser.add_argument("--key-file", type=Path, required=True)
    parser.add_argument("--token-file", type=Path, required=True)
    parser.add_argument("--port", type=int, required=True)
    parser.add_argument("--timeout", type=float, default=600)
    args = parser.parse_args()
    server = make_server(args.upstream, key_file=args.key_file, token_file=args.token_file,
                         port=args.port, timeout=args.timeout)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
        server.upstream_client.close()


if __name__ == "__main__":
    main()
