# Cursor Custom Provider — Visible Thinking Fork

> *Nghèo, không đủ ngân sách Grok Build (Cursor) nên tự host local để dùng.*

![cursor-custom-provider Banner](assets/banner.png)

> [!IMPORTANT]
> **Fork Notice:** This repository is a fork of [`xFurti/cursor-custom-provider`](https://github.com/xFurti/cursor-custom-provider), customized to **display model thinking/reasoning tokens inside Cursor IDE** and route cleanly alongside local inference servers such as **Basalt** via **Tailscale Funnel** (or Caddy / ngrok).

A lightweight, zero-dependency Python proxy for connecting OpenAI-compatible AI providers and local LLM engines to **Cursor IDE** (BYOK / Override OpenAI Base URL) with visible reasoning output.

---

## Why this fork exists

When **Override OpenAI Base URL** is enabled in Cursor IDE:

1. **Thinking / reasoning is hidden** — Cursor currently drops or hides `delta.reasoning_content` (and strips `<think>...</think>` blocks without rendering a native Thought panel) on custom OpenAI-compatible endpoints.
2. **`reasoning_effort` is omitted** — Cursor sends `reasoning_effort: null` to custom providers, so reasoning levels selected in the UI never reach the backend.
3. **Private network & model-name restrictions** — Cursor blocks `localhost` / `127.0.0.1` and intercepts built-in model prefixes (`gpt-*`, `claude-*`, `glm-*`).

### Customizations added on top of upstream

- **Highlighted, collapsible thinking (`details_badge` default):** folds streamed `reasoning_content` / `reasoning` into a collapsible block with a highlighted badge header (`<details><summary><code>💭 Thinking</code></summary>`), soft-wrapping Markdown blockquote (`> `), and `*Thought for Xs*` timer — plus 9 other configurable modes (`details_badge_open`, `callout`, `details_blockquote`, `details_open`, `details`, `blockquote`, `think_tags`, `plain`, `none`).
- **Tool-call & stream-safe closing:** automatically closes `</details>` before `content`, `tool_calls`, `finish_reason`, or `[DONE]` so Agent mode tool calls never break.
- **Clean multi-turn history:** strips proxy-injected thinking wrappers from prior `assistant` messages before forwarding to the backend, keeping context clean and preserving KV cache hits.
- **Default reasoning effort injection:** injects `default_reasoning_effort` (e.g. `high` / `xhigh`) only when the client omits thinking controls (`reasoning_effort`, `reasoning`, `enable_thinking`, `reasoning_budget`, and `chat_template_kwargs`).
- **Path-prefix & direct reverse-proxy routing:** strips an optional `path_prefix` (default `/ccp`) and supports `tunnel_provider: "none"` so you can mount the proxy under a subpath on **Tailscale Funnel** or **Caddy** without taking over `/`.
- **Low-latency streaming:** threaded `HTTP/1.1` server with `TCP_NODELAY`, chunked SSE forwarding, and zero external Python packages.

---

## Proxy Flow (`Basalt <-> cursor-custom-provider`)

```text
Internet / Cursor IDE / Codex / Browser
              │
              ▼
   Tailscale Funnel (HTTPS :443)
    ├── /     ──► http://127.0.0.1:18080
    └── /ccp  ──► http://127.0.0.1:18081  (cursor-custom-provider proxy)
                           │                         │
                           │                         └──► Basalt /v1  (thinking fold for Cursor)
                           ▼
                 front door on :18080
                   ├── /codex/v1/*   merged Codex provider
                   │     ├── Basalt ids        ──► 127.0.0.1:18082
                   │     └── opencode-go/<id>  ──► OpenCode Go
                   └── / , /v1/* , /api/* , static
                         ──► Basalt 127.0.0.1:18082
```

---

## Requirements

- **Cursor Pro plan or higher** (required for BYOK / Override OpenAI Base URL).
- **Python 3.8+** (standard library only — no `pip install` needed).
- An OpenAI-compatible backend (e.g. **Basalt** on port `18080`, LM Studio, vLLM, OpenRouter, etc.).
- A public HTTPS entry point reachable by Cursor's backend: **Tailscale Funnel** (recommended for local GPUs), **Caddy**, **ngrok**, **Cloudflare Tunnel**, or **Pinggy**.

---

## Quick Start (Basalt + Tailscale Funnel + Cursor)

### 1. Clone this fork

```bash
git clone https://github.com/LiuQBinh/cursor-custom-provider.git
cd cursor-custom-provider
```

### 2. Start Basalt on port `18080`

Start Basalt Manager (or `serve.server --port 18080`) and note your Basalt API key.

### 3. Create and edit `config.json`

```bash
cp config.json.example config.json
```

```json
{
  "port": 18081,
  "target_base_url": "http://127.0.0.1:18080/v1",
  "api_key": "<YOUR_BASALT_API_KEY>",
  "model_prefix": "local-",
  "tunnel_provider": "none",
  "public_url": "https://<your-host>.ts.net",
  "ngrok_authtoken": "",
  "ngrok_domain": "",
  "proxy_secret": "<YOUR_BASALT_API_KEY_OR_CUSTOM_SECRET>",
  "rate_limit_per_min": 0,
  "reasoning_display": "details_badge",
  "default_reasoning_effort": "high",
  "path_prefix": "/ccp"
}
```

> **Tip:** Setting `proxy_secret` to the same key as Basalt lets you reuse one API key across both `/` (Basalt) and `/ccp` (proxy). Never commit `config.json` (it is gitignored by default).

### 4. Start the proxy (port `18081`)

- **Windows (PowerShell / CMD):**
  ```powershell
  python src/cursor_proxy.py
  ```
  Or double-click `scripts/run.bat`.
- **macOS / Linux:**
  ```bash
  chmod +x scripts/run.sh
  ./scripts/run.sh
  ```
- **Validate configuration:**
  ```powershell
  python src/test.py
  ```

### 5. Configure Tailscale Funnel (one-time setup)

```powershell
# Default: route everything to Basalt (18080)
tailscale funnel --bg --https=443 --set-path=/ http://127.0.0.1:18080

# Subpath: route Cursor custom provider requests to the proxy (18081)
tailscale funnel --bg --https=443 --set-path=/ccp http://127.0.0.1:18081

# Verify active Funnel routes
tailscale funnel status
```

Expected output:

```text
https://<your-host>.ts.net (Funnel on)
|-- /    proxy http://127.0.0.1:18080
|-- /ccp proxy http://127.0.0.1:18081
```

### 6. Configure Cursor IDE

1. Open **Cursor Settings → Models → OpenAI API**.
2. Enable **OpenAI API Key** and paste your `proxy_secret`.
3. Enable **Override OpenAI Base URL** and enter:
   ```text
   https://<your-host>.ts.net/ccp/v1
   ```
4. Click **+ Add Custom Model** and add your model ID (e.g. `qwen4`, `inkling`, `mistral`, or `local-qwen4`).

---

## Codex provider (`binh-tplink`)

`src/codex_provider.py` is the live public process on `:18080`. Funnel `/` and `binh.tplinkdns.com:18080` both land here. `/` stays Basalt. Codex uses the separate base URL `/codex/v1`, accepts the existing Basalt bearer key, and merges two upstreams:

- **Basalt** model ids stay unchanged (`mistral`, `qwen4`, `inkling`, `gemma`, …).
- **OpenCode Go** model ids are published as `opencode-go/<id>` (for example `opencode-go/muse-ember-1.1`).

Codex uses `GET /codex/v1/models` and `POST /codex/v1/responses`. OpenCode Go MCP tools are flattened on the way in and restored to `namespace` + bare `name` on the way out, so calls such as `mcp__cua_repl` / `js` reach the Codex router. Copy `codex_provider.json.example` to `codex_provider.json` and put the OpenCode Go key in `secrets/opencode-go.key`. Do not commit those files.

`src/catalog_adapter.py` serves Codex catalog JSON on `127.0.0.1:18089`.

---

## Configuration Reference

All keys in `config.json` can also be overridden via environment variables (useful for Docker).

| Key | Env Var | Default | Description |
|---|---|---|---|
| `port` | `PORT` | `8080` | Local port the proxy listens on (e.g. `18081`). |
| `target_base_url` | `TARGET_BASE_URL` | — | Upstream OpenAI-compatible base URL (e.g. `http://127.0.0.1:18080/v1`). |
| `api_key` | `API_KEY` | `""` | Upstream provider API key. |
| `model_prefix` | `MODEL_PREFIX` | `nry-` | Optional prefix stripped from model IDs before forwarding (models without the prefix are forwarded as-is). |
| `proxy_secret` | `PROXY_SECRET` | `""` | Bearer secret required from Cursor (`Authorization: Bearer <proxy_secret>`). |
| `rate_limit_per_min` | `RATE_LIMIT_PER_MIN` | `0` | Per-IP token-bucket rate limit (`0` = unlimited). |
| `tunnel_provider` | `TUNNEL_PROVIDER` | `ngrok` | `none` / `direct` (Tailscale Funnel, Caddy, reverse proxy), `ngrok`, `cloudflare`, or `pinggy`. |
| `public_url` | `PUBLIC_URL` | `""` | Public URL printed in the startup banner when `tunnel_provider` is `none`. |
| `path_prefix` | `PATH_PREFIX` | `/ccp` | Optional URL path prefix stripped by the proxy so both `/v1/...` and `/ccp/v1/...` work. |
| `reasoning_display` | `REASONING_DISPLAY` | `details_badge` | Thinking rendering mode in Cursor / Grok Build (see table below). |
| `default_reasoning_effort` | `DEFAULT_REASONING_EFFORT` | `""` | Default `reasoning_effort` (`high`, `xhigh`, `low`, etc.) injected when the client omits thinking parameters. |

### `reasoning_display` Modes

| Mode | Output format | Behavior in Cursor / Grok Build |
|---|---|---|
| `details_badge` *(default)* | `<details><summary><code>💭 Thinking</code></summary>` + `> ...` + timer | Highlighted badge header, soft-wrapping blockquote, and timer; collapsed by default. |
| `details_badge_open` | `<details open><summary><code>💭 Thinking</code></summary>` + `> ...` + timer | Same highlighted badge + wrapping blockquote, expanded live while streaming; click to collapse. |
| `callout` | `> **\`💭 Thinking\`**` + `> ...` + timer + `---` | Always-visible highlighted callout with badge header and horizontal divider. |
| `details_blockquote` | `<details><summary>Thinking</summary>` + `> ...` | Minimal collapsible block with dimmed blockquote inside. |
| `details_open` | `<details open><summary>Thinking</summary>` + `> ...` | Expanded minimal blockquote; click to collapse. |
| `details` | `<details><summary>Thinking</summary>` + plain text | Collapsible block with standard text inside. |
| `blockquote` | `> *Thinking...*\n> ...` + `---` | Always visible dimmed blockquote streaming live (not collapsible). |
| `think_tags` | `<think>...</think>` | Wraps in `<think>` tags (note: current BYOK builds hide `<think>` blocks). |
| `plain` | Raw text + `\n\n` | Plain text folded directly before the answer. |
| `none` | Unmodified stream | Leaves `delta.reasoning_content` untouched without folding into `content`. |

---

## Other Deployment Options

- **Docker / Caddy:** `Dockerfile`, `docker-compose.yml`, and `Caddyfile` are included for running behind Caddy on a fixed hostname.
- **Built-in tunnels:** Set `tunnel_provider` to `ngrok` (with `ngrok_authtoken` + optional static `ngrok_domain`), `cloudflare` (auto-downloads `cloudflared`), or `pinggy` (SSH reverse tunnel, 60-minute free sessions).

---

## Security

- Always configure a strong `proxy_secret` whenever exposing the proxy publicly.
- Client-facing HTTP errors return generic messages; detailed request/response logs are written locally to `logs/proxy_log.txt`.
- `config.json` and `logs/` are gitignored to prevent leaking API keys.

---

## Credits & License

- Forked from [`xFurti/cursor-custom-provider`](https://github.com/xFurti/cursor-custom-provider) and customized for visible thinking and Basalt / Tailscale Funnel routing.
- Licensed under the [MIT License](LICENSE). Use at your own risk; check your provider's and Cursor's Terms of Service.
