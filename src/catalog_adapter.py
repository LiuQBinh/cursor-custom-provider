#!/usr/bin/env python3
"""Local Codex catalog adapter for the merged binh-tplink provider.

Reads the provider base URL, fetches /models with the caller's Authorization
header, and converts the OpenAI model list into Codex catalog JSON.
"""
from __future__ import annotations

import json
import os
import sys
import urllib.error
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
PROJECT_ROOT = os.path.dirname(SCRIPT_DIR)
CONFIG_PATH = os.path.join(PROJECT_ROOT, "codex_provider.json")

HOST = os.environ.get("CATALOG_HOST", "127.0.0.1")
PORT = int(os.environ.get("CATALOG_PORT", "18089"))
PROVIDER_ID = os.environ.get("CATALOG_PROVIDER", "binh-tplink")
DEFAULT_BASE_URL = os.environ.get("CATALOG_BASE_URL", "http://127.0.0.1:18080/codex/v1")


def load_base_url() -> str:
    env = os.environ.get("CATALOG_BASE_URL")
    if env:
        return env.rstrip("/")
    if os.path.exists(CONFIG_PATH):
        try:
            with open(CONFIG_PATH, "r", encoding="utf-8") as handle:
                config = json.load(handle)
            public = str(config.get("public_base_url") or "").strip()
            if public:
                return public.rstrip("/")
            port = int(config.get("listen_port") or 18080)
            return f"http://127.0.0.1:{port}/codex/v1"
        except Exception:
            pass
    return DEFAULT_BASE_URL.rstrip("/")


def _label_for(model: dict) -> str:
    owned = str(model.get("owned_by") or "").lower()
    model_id = str(model.get("id") or "")
    raw_name = model.get("name") if isinstance(model.get("name"), str) else ""
    if owned.startswith("opencode") or model_id.startswith("opencode-go/"):
        pretty = raw_name.replace("[OpenCode] ", "").strip() or model_id.split("/", 1)[-1]
        return f"[OpenCode] {pretty}"
    pretty = raw_name.replace("[Basalt] ", "").strip() or model_id
    return f"[Basalt] {pretty}"


def catalog_entry(model: dict, priority: int) -> dict:
    model_id = str(model.get("id") or "")
    context = model.get("context_length") or model.get("context_window")
    if not context and isinstance(model.get("limit"), dict):
        context = model["limit"].get("context")
    if not context and isinstance(model.get("meta"), dict):
        context = model["meta"].get("n_ctx")
    modalities = ["text"]
    architecture = model.get("architecture") if isinstance(model.get("architecture"), dict) else {}
    if isinstance(architecture.get("input_modalities"), list):
        modalities = [item for item in architecture["input_modalities"] if item in ("text", "image")] or ["text"]
    elif isinstance(model.get("modalities"), dict) and isinstance(model["modalities"].get("input"), list):
        modalities = [item for item in model["modalities"]["input"] if item in ("text", "image")] or ["text"]
    reasoning = model.get("reasoning") if isinstance(model.get("reasoning"), dict) else {}
    efforts = []
    if isinstance(reasoning.get("supported_efforts"), list):
        efforts.extend(item for item in reasoning["supported_efforts"] if isinstance(item, str))
    capabilities = model.get("capabilities") if isinstance(model.get("capabilities"), dict) else {}
    cap_reasoning = capabilities.get("reasoning") if isinstance(capabilities.get("reasoning"), dict) else {}
    if isinstance(cap_reasoning.get("effort"), list):
        efforts.extend(item for item in cap_reasoning["effort"] if isinstance(item, str))
    ordered = []
    for effort in efforts:
        if effort not in ordered and effort != "none":
            ordered.append(effort)
    supported = [{"effort": effort, "description": str(effort)} for effort in ordered]
    default_effort = "medium" if "medium" in ordered else (ordered[0] if ordered else None)
    description = model.get("description") if isinstance(model.get("description"), str) else _label_for(model)
    return {
        "slug": model_id,
        "display_name": _label_for(model),
        "description": description,
        "default_reasoning_level": default_effort,
        "supported_reasoning_levels": supported,
        "shell_type": "unified_exec",
        "visibility": "list",
        "supported_in_api": True,
        "priority": priority,
        "base_instructions": "You are a helpful coding assistant.",
        "support_verbosity": False,
        "default_reasoning_summary": "none",
        "truncation_policy": {"limit": 10000, "mode": "tokens"},
        "context_window": int(context) if context else 128000,
        "effective_context_window_percent": 95,
        "input_modalities": modalities,
        "supports_reasoning_summaries": False,
        "experimental_supported_tools": [],
    }


def fetch_models(base_url: str, authorization: str) -> dict:
    url = base_url.rstrip("/") + "/models"
    headers = {"Accept": "application/json"}
    if authorization:
        headers["Authorization"] = authorization
    request = urllib.request.Request(url, headers=headers)
    with urllib.request.urlopen(request, timeout=20) as response:
        return json.loads(response.read().decode("utf-8"))


class CatalogHandler(BaseHTTPRequestHandler):
    def log_message(self, format, *args):
        sys.stderr.write("[catalog] " + (format % args) + "\n")

    def _json(self, status: int, payload: dict):
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Access-Control-Allow-Origin", "*")
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        path = self.path.split("?", 1)[0]
        expected = f"/providers/{PROVIDER_ID}/models.json"
        if path not in (expected, "/models.json"):
            self._json(404, {"error": {"message": "not found"}})
            return
        try:
            payload = fetch_models(load_base_url(), self.headers.get("Authorization", ""))
        except urllib.error.HTTPError as exc:
            self._json(exc.code, {"error": {"message": "upstream catalog error"}})
            return
        except Exception:
            self._json(502, {"error": {"message": "catalog adapter could not reach provider"}})
            return
        rows = payload.get("data") if isinstance(payload.get("data"), list) else payload.get("models")
        if not isinstance(rows, list):
            rows = []
        models = [catalog_entry(row, index + 1) for index, row in enumerate(rows) if isinstance(row, dict) and row.get("id")]
        self._json(200, {"models": models})


def run():
    server = ThreadingHTTPServer((HOST, PORT), CatalogHandler)
    print(f"catalog adapter listening on http://{HOST}:{PORT}/providers/{PROVIDER_ID}/models.json", flush=True)
    server.serve_forever()


if __name__ == "__main__":
    run()
