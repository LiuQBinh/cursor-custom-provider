#!/usr/bin/env python3
"""Create gitignored runtime files for the merged Codex provider. Never prints secrets."""
from __future__ import annotations

import json
import os
import re
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SECRETS = ROOT / "secrets"
CONFIG = ROOT / "codex_provider.json"
KEY_FILE = SECRETS / "opencode-go.key"
CODEX_CONFIG = Path.home() / ".codex" / "config.toml"
ENGINE_KEY = Path.home() / "AppData" / "Local" / "Basalt" / "Manager" / "engine.key"


def go_key_from_codex() -> str:
    text = CODEX_CONFIG.read_text(encoding="utf-8")
    match = re.search(r'experimental_bearer_token\s*=\s*"([^"]+)"', text)
    if not match:
        raise SystemExit("OpenCode Go token not found in Codex config")
    token = match.group(1).strip()
    if not token.startswith("oc_sk_"):
        raise SystemExit("Codex OpenCode token is not a Go key")
    return token


def main():
    if not ENGINE_KEY.exists():
        raise SystemExit("Basalt engine key file is missing")
    SECRETS.mkdir(exist_ok=True)
    KEY_FILE.write_text(go_key_from_codex() + "\n", encoding="utf-8")
    config = {
        "listen_host": "0.0.0.0",
        "listen_port": 18080,
        "public_base_url": "http://127.0.0.1:18080/codex/v1",
        "basalt_base_url": "http://127.0.0.1:18082/v1",
        "basalt_key_file": str(ENGINE_KEY).replace("\\", "/"),
        "client_key_file": str(ENGINE_KEY).replace("\\", "/"),
        "opencode_base_url": "https://opencode.ai/zen/go/v1",
        "opencode_key_file": "secrets/opencode-go.key",
        "opencode_prefix": "opencode-go/",
        "opencode_session": "codex-desktop-session-01",
    }
    CONFIG.write_text(json.dumps(config, indent=2) + "\n", encoding="utf-8")
    print("wrote gitignored provider config and OpenCode key file")
    print("basalt_key_file_exists", ENGINE_KEY.exists())
    print("opencode_key_len", len(KEY_FILE.read_text(encoding="utf-8").strip()))


if __name__ == "__main__":
    main()
