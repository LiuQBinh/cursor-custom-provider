#!/usr/bin/env python3
"""Public front door on :18080.

`/` stays Basalt: dashboard and Basalt `/v1` are reverse-proxied unchanged.
`/codex/v1` is the merged Codex provider for Basalt + OpenCode Go.

Codex contract:
  GET  /codex/v1/models
  POST /codex/v1/responses
  POST /codex/v1/chat/completions

Basalt model ids stay unchanged. OpenCode Go ids are published as
opencode-go/<upstream-id>. Client auth is the existing Basalt bearer key.
"""
from __future__ import annotations

import hmac
import http.client
import json
import os
import socket
import sys
import threading
import time
import traceback
import urllib.error
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlsplit

SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
PROJECT_ROOT = os.path.dirname(SCRIPT_DIR)
if SCRIPT_DIR not in sys.path:
    sys.path.insert(0, SCRIPT_DIR)

from mcp_rewrite import SSERestore, flatten_request, repair_request_input, restore_payload  # noqa: E402

CONFIG_PATH = os.path.join(PROJECT_ROOT, "codex_provider.json")
LOGS_DIR = os.path.join(PROJECT_ROOT, "logs")
LOG_PATH = os.path.join(LOGS_DIR, "codex_provider.log")
HOP_BY_HOP = {
    "connection", "keep-alive", "proxy-authenticate", "proxy-authorization",
    "te", "trailers", "transfer-encoding", "upgrade", "host", "content-length",
}

_config = {}
_basalt_ids = set()
_opencode_ids = set()
_opencode_efforts = {}
_id_lock = threading.Lock()
EFFORT_ORDER = ("none", "minimal", "low", "medium", "high", "xhigh", "max")


def log(message: str) -> None:
    try:
        os.makedirs(LOGS_DIR, exist_ok=True)
        with open(LOG_PATH, "a", encoding="utf-8") as handle:
            handle.write(time.strftime("%Y-%m-%d %H:%M:%S ") + message + "\n")
    except Exception:
        pass
    print(message, flush=True)


def read_secret_file(path: str) -> str:
    if not path:
        return ""
    full = path if os.path.isabs(path) else os.path.join(PROJECT_ROOT, path)
    with open(full, "r", encoding="utf-8") as handle:
        return handle.read().strip()


def load_config() -> dict:
    config = {
        "listen_host": "0.0.0.0",
        "listen_port": 18080,
        "basalt_base_url": "http://127.0.0.1:18082/v1",
        "basalt_key_file": "",
        "client_key_file": "",
        "opencode_base_url": "https://opencode.ai/zen/go/v1",
        "opencode_key_file": "secrets/opencode-go.key",
        "opencode_prefix": "opencode-go/",
        "opencode_session": "codex-desktop-session-01",
    }
    if os.path.exists(CONFIG_PATH):
        with open(CONFIG_PATH, "r", encoding="utf-8") as handle:
            config.update(json.load(handle))
    env_map = {
        "listen_host": "CODEX_PROVIDER_HOST",
        "listen_port": "CODEX_PROVIDER_PORT",
        "basalt_base_url": "BASALT_BASE_URL",
        "opencode_base_url": "OPENCODE_GO_BASE_URL",
        "opencode_prefix": "OPENCODE_GO_PREFIX",
        "opencode_session": "OPENCODE_SESSION",
    }
    for key, env_name in env_map.items():
        value = os.environ.get(env_name)
        if value not in (None, ""):
            config[key] = int(value) if key == "listen_port" else value
    config["basalt_base_url"] = str(config["basalt_base_url"]).rstrip("/")
    config["opencode_base_url"] = str(config["opencode_base_url"]).rstrip("/")
    config["client_key"] = os.environ.get("CODEX_PROVIDER_KEY") or read_secret_file(config.get("client_key_file") or "")
    config["basalt_key"] = os.environ.get("BASALT_API_KEY") or read_secret_file(config.get("basalt_key_file") or "") or config["client_key"]
    config["opencode_key"] = os.environ.get("OPENCODE_GO_API_KEY") or read_secret_file(config.get("opencode_key_file") or "")
    if not config["client_key"]:
        raise SystemExit("client key is not configured")
    if not config["opencode_key"]:
        raise SystemExit("OpenCode Go key is not configured")
    return config


def origin_of(base_url: str) -> str:
    parts = urlsplit(base_url)
    return f"{parts.scheme}://{parts.netloc}"


CODEX_PREFIX = "/codex"


def codex_api_path(path: str) -> str | None:
    """Return the Codex API path after stripping /codex, else None."""
    if path == CODEX_PREFIX or path == CODEX_PREFIX + "/":
        return "/"
    prefix = CODEX_PREFIX + "/"
    if path.startswith(prefix):
        return path[len(CODEX_PREFIX):] or "/"
    return None


def join_url(base: str, path: str) -> str:
    if path.startswith("/v1/"):
        return base.rstrip("/") + path[3:]
    if path == "/v1":
        return base.rstrip("/")
    return origin_of(base) + path


def bearer_token(handler: BaseHTTPRequestHandler) -> str:
    auth = handler.headers.get("Authorization", "")
    if auth.lower().startswith("bearer "):
        return auth[7:].strip()
    return handler.headers.get("x-api-key", "").strip()


def authorized(handler: BaseHTTPRequestHandler) -> bool:
    given = bearer_token(handler)
    expected = _config["client_key"]
    if given and expected and len(given) == len(expected) and hmac.compare_digest(given, expected):
        return True
    return False


def http_json(url: str, headers: dict, timeout: int = 20) -> dict:
    request = urllib.request.Request(url, headers=headers)
    with urllib.request.urlopen(request, timeout=timeout) as response:
        return json.loads(response.read().decode("utf-8"))


def fetch_basalt_models() -> list:
    payload = http_json(
        _config["basalt_base_url"] + "/models",
        {"Authorization": "Bearer " + _config["basalt_key"], "Accept": "application/json"},
    )
    rows = payload.get("data") if isinstance(payload.get("data"), list) else payload.get("models")
    return [row for row in (rows or []) if isinstance(row, dict) and row.get("id")]


def fetch_opencode_models() -> list:
    payload = http_json(
        _config["opencode_base_url"] + "/models",
        {
            "Authorization": "Bearer " + _config["opencode_key"],
            "Accept": "application/json",
            "User-Agent": "codex-provider",
            "x-opencode-session": _config["opencode_session"],
        },
    )
    rows = payload.get("data") if isinstance(payload.get("data"), list) else payload.get("models")
    return [row for row in (rows or []) if isinstance(row, dict) and row.get("id")]


def decorate_basalt(row: dict) -> dict:
    out = dict(row)
    model_id = str(out.get("id"))
    out["owned_by"] = "basalt"
    pretty = out.get("name") if isinstance(out.get("name"), str) and out.get("name") else model_id
    if not str(pretty).startswith("[Basalt]"):
        out["name"] = f"[Basalt] {pretty}"
    return out


def opencode_efforts(row: dict) -> list:
    efforts = []
    reasoning = row.get("reasoning") if isinstance(row.get("reasoning"), dict) else {}
    if isinstance(reasoning.get("supported_efforts"), list):
        efforts.extend(item for item in reasoning["supported_efforts"] if isinstance(item, str))
    capabilities = row.get("capabilities") if isinstance(row.get("capabilities"), dict) else {}
    cap_reasoning = capabilities.get("reasoning") if isinstance(capabilities.get("reasoning"), dict) else {}
    if isinstance(cap_reasoning.get("effort"), list):
        efforts.extend(item for item in cap_reasoning["effort"] if isinstance(item, str))
    seen = []
    for effort in efforts:
        if effort not in seen:
            seen.append(effort)
    return seen


def decorate_opencode(row: dict) -> dict:
    out = dict(row)
    upstream_id = str(out.get("id"))
    prefix = _config["opencode_prefix"]
    out["id"] = upstream_id if upstream_id.startswith(prefix) else prefix + upstream_id
    out["owned_by"] = "opencode-go"
    pretty = out.get("name") if isinstance(out.get("name"), str) and out.get("name") else upstream_id
    pretty = pretty.replace("[OpenCode] ", "")
    out["name"] = f"[OpenCode] {pretty}"
    out["upstream_id"] = upstream_id
    return out


def merged_models() -> dict:
    basalt_rows = []
    opencode_rows = []
    errors = []
    try:
        basalt_rows = [decorate_basalt(row) for row in fetch_basalt_models()]
    except Exception as exc:
        errors.append("basalt")
        log(f"[models] Basalt catalog failed: {type(exc).__name__}")
    try:
        opencode_rows = [decorate_opencode(row) for row in fetch_opencode_models()]
    except Exception as exc:
        errors.append("opencode")
        log(f"[models] OpenCode catalog failed: {type(exc).__name__}")
    if not basalt_rows and "basalt" in errors:
        raise RuntimeError("Basalt catalog unavailable")
    seen = set()
    merged = []
    for row in basalt_rows + opencode_rows:
        model_id = row["id"]
        if model_id in seen:
            log(f"[models] skipped colliding id {model_id}")
            continue
        seen.add(model_id)
        merged.append(row)
    with _id_lock:
        _basalt_ids.clear()
        _basalt_ids.update(row["id"] for row in basalt_rows)
        _opencode_ids.clear()
        _opencode_ids.update(str(row.get("upstream_id") or row["id"]) for row in opencode_rows)
        _opencode_ids.update(row["id"] for row in opencode_rows)
        _opencode_efforts.clear()
        for row in opencode_rows:
            efforts = opencode_efforts(row)
            if not efforts:
                continue
            _opencode_efforts[row["id"]] = efforts
            upstream = str(row.get("upstream_id") or "")
            if upstream:
                _opencode_efforts[upstream] = efforts
    return {"object": "list", "data": merged, "models": merged}


def current_reasoning_effort(body: dict):
    if isinstance(body.get("reasoning_effort"), str):
        return body.get("reasoning_effort")
    reasoning = body.get("reasoning")
    if isinstance(reasoning, dict) and isinstance(reasoning.get("effort"), str):
        return reasoning.get("effort")
    return None


def normalize_opencode_reasoning(body: dict, upstream_model: str) -> dict:
    """Map Codex effort values OpenCode rejects, especially none on Muse models."""
    effort = current_reasoning_effort(body)
    if not effort:
        return body
    effort = effort.strip().lower()
    with _id_lock:
        supported = list(_opencode_efforts.get(upstream_model) or [])
    if effort in supported:
        chosen = effort
    elif effort in ("none", "off", "disabled") and "none" not in supported:
        chosen = "minimal" if (not supported or "minimal" in supported) else supported[0]
    elif supported:
        chosen = "medium" if "medium" in supported else supported[0]
    else:
        chosen = "minimal" if effort in ("none", "off", "disabled") else effort
    if chosen == effort and body.get("reasoning_effort") == chosen:
        reasoning = body.get("reasoning")
        if not isinstance(reasoning, dict) or reasoning.get("effort") in (None, chosen):
            return body
    out = dict(body)
    if "reasoning_effort" in out or not isinstance(out.get("reasoning"), dict):
        out["reasoning_effort"] = chosen
    reasoning = out.get("reasoning")
    if isinstance(reasoning, dict):
        reasoning = dict(reasoning)
        reasoning["effort"] = chosen
        out["reasoning"] = reasoning
    elif "reasoning_effort" not in body:
        out["reasoning"] = {"effort": chosen}
    if chosen != effort:
        log(f"[reasoning] {upstream_model} {effort} -> {chosen}")
    return out


def route_model(model: str) -> tuple:
    """Return (route, upstream_model_id)."""
    model = str(model or "")
    prefix = _config["opencode_prefix"]
    with _id_lock:
        basalt_ids = set(_basalt_ids)
        opencode_ids = set(_opencode_ids)
    if model in basalt_ids:
        return "basalt", model
    if prefix and model.startswith(prefix):
        return "opencode", model[len(prefix):]
    if model in opencode_ids:
        return "opencode", model[len(prefix):] if model.startswith(prefix) else model
    # Refresh catalogs once for cold starts / new aliases.
    try:
        merged_models()
    except Exception:
        pass
    with _id_lock:
        if model in _basalt_ids:
            return "basalt", model
        if prefix and model.startswith(prefix):
            return "opencode", model[len(prefix):]
        if model in _opencode_ids:
            return "opencode", model
    return "basalt", model


def session_id_for(handler: BaseHTTPRequestHandler, body: dict) -> str:
    incoming = handler.headers.get("x-opencode-session") or handler.headers.get("session_id")
    if incoming:
        return incoming.strip()
    for key in ("prompt_cache_key", "conversation", "session_id"):
        value = body.get(key) if isinstance(body, dict) else None
        if isinstance(value, str) and value.strip():
            return value.strip()
        if isinstance(value, dict) and isinstance(value.get("id"), str):
            return value["id"]
    return _config["opencode_session"]


def copy_request_headers(handler: BaseHTTPRequestHandler, extra: dict) -> dict:
    headers = {}
    for key, value in handler.headers.items():
        if key.lower() in HOP_BY_HOP or key.lower() == "authorization":
            continue
        headers[key] = value
    headers.update(extra)
    return headers


class ProviderHandler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, format, *args):
        log("%s - %s" % (self.address_string(), format % args))

    def _send_json(self, status: int, payload: dict):
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Access-Control-Allow-Origin", "*")
        self.end_headers()
        self.wfile.write(body)

    def _unauthorized(self):
        self._send_json(401, {"error": {"type": "authentication_error", "message": "missing or wrong API key"}})

    def _path(self) -> str:
        return self.path.split("?", 1)[0]

    def _codex_path(self) -> str | None:
        return codex_api_path(self._path())

    def _is_codex_v1(self, path: str) -> bool:
        return path == "/v1" or path.startswith("/v1/") or path in ("/models", "/models/") or path.startswith("/models/")

    def do_OPTIONS(self):
        if self._codex_path() is None:
            self._proxy_basalt_raw()
            return
        self.send_response(200)
        self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header("Access-Control-Allow-Methods", "GET, POST, OPTIONS")
        self.send_header("Access-Control-Allow-Headers", "Content-Type, Authorization, x-api-key, x-opencode-session")
        self.send_header("Content-Length", "0")
        self.end_headers()

    def do_GET(self):
        path = self._codex_path()
        if path is None:
            self._proxy_basalt_raw()
            return
        if path in ("/v1/models", "/v1/models/", "/models", "/models/"):
            if not authorized(self):
                self._unauthorized()
                return
            try:
                payload = merged_models()
            except Exception:
                self._send_json(502, {"error": {"message": "model catalog unavailable"}})
                return
            self._send_json(200, payload)
            log(f"[GET] /codex/v1/models {len(payload['data'])} models")
            return
        if path.startswith("/v1/models/") or path.startswith("/models/"):
            if not authorized(self):
                self._unauthorized()
                return
            model_id = path.split("/models/", 1)[1]
            try:
                payload = merged_models()
            except Exception:
                self._send_json(502, {"error": {"message": "model catalog unavailable"}})
                return
            for row in payload["data"]:
                if row.get("id") == model_id:
                    self._send_json(200, row)
                    return
            self._send_json(404, {"error": {"message": "model not found"}})
            return
        if self._is_codex_v1(path) and not authorized(self):
            self._unauthorized()
            return
        self._send_json(404, {"error": {"message": "not found"}})

    def do_POST(self):
        path = self._codex_path()
        if path is None:
            self._proxy_basalt_raw()
            return
        if path in ("/v1/responses", "/v1/responses/", "/responses", "/responses/",
                    "/v1/chat/completions", "/v1/chat/completions/", "/chat/completions", "/chat/completions/"):
            if not authorized(self):
                self._unauthorized()
                return
            self._handle_inference(path)
            return
        if self._is_codex_v1(path) and not authorized(self):
            self._unauthorized()
            return
        self._send_json(404, {"error": {"message": "not found"}})

    def do_PUT(self):
        self._proxy_basalt_raw()

    def do_DELETE(self):
        self._proxy_basalt_raw()

    def do_PATCH(self):
        self._proxy_basalt_raw()

    def do_HEAD(self):
        self._proxy_basalt_raw()

    def _read_body(self) -> bytes:
        length = int(self.headers.get("Content-Length") or 0)
        return self.rfile.read(length) if length else b""

    def _handle_inference(self, path: str):
        started = time.time()
        raw = self._read_body()
        try:
            body = json.loads(raw.decode("utf-8") or "{}")
        except Exception:
            self._send_json(400, {"error": {"message": "Invalid JSON"}})
            return
        if not isinstance(body, dict):
            self._send_json(400, {"error": {"message": "Invalid JSON"}})
            return
        requested = str(body.get("model") or "")
        route, upstream_model = route_model(requested)
        body["model"] = upstream_model
        body = repair_request_input(body)
        mapping = {}
        if route == "opencode":
            try:
                if not _opencode_efforts:
                    merged_models()
            except Exception:
                pass
            body = normalize_opencode_reasoning(body, upstream_model)
            body, mapping = flatten_request(body)
            url = _config["opencode_base_url"] + ("/responses" if "responses" in path else "/chat/completions")
            headers = {
                "Authorization": "Bearer " + _config["opencode_key"],
                "Content-Type": "application/json",
                "Accept": self.headers.get("Accept") or "application/json",
                "User-Agent": "codex-provider",
                "x-opencode-session": session_id_for(self, body),
            }
        else:
            url = _config["basalt_base_url"] + ("/responses" if "responses" in path else "/chat/completions")
            headers = {
                "Authorization": "Bearer " + _config["basalt_key"],
                "Content-Type": "application/json",
                "Accept": self.headers.get("Accept") or "application/json",
            }
        log(f"[POST] {path} model={requested} route={route} stream={bool(body.get('stream'))}")
        request = urllib.request.Request(url, data=json.dumps(body).encode("utf-8"), headers=headers, method="POST")
        try:
            with urllib.request.urlopen(request, timeout=600) as response:
                self._relay_upstream(response, rewrite=(route == "opencode"), mapping=mapping, stream=bool(body.get("stream")))
            log(f"[POST] {requested} {route} {int((time.time() - started) * 1000)}ms")
        except urllib.error.HTTPError as exc:
            err = exc.read()
            self.send_response(exc.code)
            self.send_header("Content-Type", exc.headers.get("Content-Type") or "application/json")
            self.send_header("Content-Length", str(len(err)))
            self.send_header("Access-Control-Allow-Origin", "*")
            self.end_headers()
            self.wfile.write(err)
            detail = ""
            try:
                parsed = json.loads(err.decode("utf-8", "replace"))
                message = ((parsed.get("error") or {}) if isinstance(parsed, dict) else {}).get("message")
                if isinstance(message, str):
                    detail = " " + message[:180]
            except Exception:
                detail = ""
            log(f"[POST] upstream HTTP {exc.code} route={route} model={requested}{detail}")
        except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError):
            log(f"[POST] client closed route={route} model={requested}")
        except Exception as exc:
            log(f"[POST] proxy error route={route} model={requested} {type(exc).__name__}: {exc}")
            self._send_json(502, {"error": {"message": "upstream request failed"}})

    def _relay_upstream(self, response, rewrite: bool, mapping: dict, stream: bool):
        self.send_response(response.status)
        content_type = response.headers.get("Content-Type") or ("text/event-stream" if stream else "application/json")
        self.send_header("Content-Type", content_type)
        self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header("Cache-Control", "no-cache")
        self.send_header("X-Accel-Buffering", "no")
        is_sse = stream or "text/event-stream" in content_type
        if is_sse:
            self.send_header("Transfer-Encoding", "chunked")
            self.end_headers()
            rewriter = SSERestore(mapping) if rewrite else None
            while True:
                chunk = response.read(1024)
                if not chunk:
                    break
                if rewriter:
                    chunk = rewriter.feed(chunk)
                if chunk:
                    self._write_chunk(chunk)
            if rewriter:
                tail = rewriter.finish()
                if tail:
                    self._write_chunk(tail)
            self.wfile.write(b"0\r\n\r\n")
            self.wfile.flush()
            return
        raw = response.read()
        if rewrite:
            try:
                obj = json.loads(raw.decode("utf-8"))
                raw = json.dumps(restore_payload(obj, mapping), ensure_ascii=False).encode("utf-8")
            except Exception:
                pass
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)

    def _write_chunk(self, data: bytes):
        if not data:
            return
        self.wfile.write(b"%X\r\n" % len(data))
        self.wfile.write(data)
        self.wfile.write(b"\r\n")
        self.wfile.flush()

    def _proxy_basalt_raw(self):
        body = self._read_body() if self.command in ("POST", "PUT", "PATCH", "DELETE") else None
        target = urlsplit(origin_of(_config["basalt_base_url"]))
        headers = {}
        for key, value in self.headers.items():
            lowered = key.lower()
            if lowered in HOP_BY_HOP and lowered != "host":
                continue
            if lowered == "content-length":
                continue
            headers[key] = value
        # Keep the browser Host so Basalt's same-origin checks still match the public page.
        headers["Host"] = self.headers.get("Host") or f"{target.hostname}:{target.port}"
        if body is not None:
            headers["Content-Length"] = str(len(body))
        conn = None
        try:
            conn = http.client.HTTPConnection(target.hostname, target.port or 80, timeout=600)
            conn.request(self.command, self.path, body=body, headers=headers)
            response = conn.getresponse()
            content_type = response.getheader("Content-Type") or ""
            stream = (
                "text/event-stream" in content_type
                or (response.getheader("Transfer-Encoding") or "").lower() == "chunked"
                or response.getheader("Content-Length") is None
            )
            self.send_response(response.status)
            for key, value in response.getheaders():
                lowered = key.lower()
                if lowered in HOP_BY_HOP or lowered in ("content-length", "server", "date"):
                    continue
                self.send_header(key, value)
            if stream and self.command != "HEAD":
                self.send_header("Transfer-Encoding", "chunked")
                self.send_header("Cache-Control", "no-cache")
                self.send_header("X-Accel-Buffering", "no")
                self.end_headers()
                while True:
                    chunk = response.read(1024)
                    if not chunk:
                        break
                    self._write_chunk(chunk)
                self.wfile.write(b"0\r\n\r\n")
                self.wfile.flush()
            else:
                payload = b"" if self.command == "HEAD" else response.read()
                self.send_header("Content-Length", str(len(payload)))
                self.end_headers()
                if self.command != "HEAD":
                    self.wfile.write(payload)
        except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError):
            log(f"[proxy] client closed {self.command} {self.path}")
        except Exception as exc:
            log(f"[proxy] basalt {self.command} {self.path} {type(exc).__name__}")
            try:
                self._send_json(502, {"error": {"message": "basalt unavailable"}})
            except Exception:
                pass
        finally:
            if conn is not None:
                conn.close()


class ProviderServer(ThreadingHTTPServer):
    # Dashboard loads two dozen assets at once through Funnel; the default
    # backlog of 5 drops the extras and Tailscale reports those as 502.
    request_queue_size = 256
    daemon_threads = True

    def handle_error(self, request, client_address):
        err = sys.exc_info()[1]
        if isinstance(err, (ConnectionResetError, BrokenPipeError, ConnectionAbortedError)):
            return
        log("[server] " + traceback.format_exc().splitlines()[-1])


def run():
    global _config
    _config = load_config()
    try:
        merged_models()
    except Exception:
        log("[startup] initial catalog merge failed; continuing")
    host = _config["listen_host"]
    port = int(_config["listen_port"])
    server = ProviderServer((host, port), ProviderHandler)
    try:
        server.socket.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
    except Exception:
        pass
    log(f"codex provider listening on {host}:{port}")
    log(f"basalt upstream {_config['basalt_base_url']}")
    log(f"opencode upstream {_config['opencode_base_url']}")
    server.serve_forever()


if __name__ == "__main__":
    run()
